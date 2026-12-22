"""Scheduled tasks, the memory review, updates and the webhook."""

import asyncio
import time

import httpx
import pytest

from subpilot import task_runs, updates
from subpilot.files import read_json, write_json
from subpilot.scheduler import Task
from subpilot.telegram import TelegramError

from .conftest import Harness

PAST = 1_000_000_000.0


def add(bot: Harness, prompt: str, **more: object) -> Task:
    task = bot.daemon.scheduler.add("Job", "0 8 * * *", prompt, **more)  # type: ignore[arg-type]
    return task


async def test_task_runs_in_a_fresh_conversation(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    await bot.idle()
    bot.daemon.scheduler.start(add(bot, "SAY the news", topic=4))
    await bot.answers("the news", topic=4)
    call = bot.calls()[-1]
    assert call["session"] is None and 'existing scheduled task "Job"' in call["prompt"]
    assert len(bot.daemon.state.topic(0).current.sessions) == 1


async def test_silent_and_failures(bot: Harness) -> None:
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "SAY [SILENT]"))
    await bot.until(lambda: bot.calls() and not bot.daemon.scheduler._running)
    assert bot.telegram.texts() == []
    bot.mode("claude", "crash")
    bot.daemon.scheduler.start(add(bot, "SAY x"))
    await bot.shows("panic: something broke")


@pytest.mark.parametrize(("command", "message", "result"), [
    ("echo 91 %; echo noise >&2", "91 %", "succeeded · delivered"),
    ("echo noise >&2", None, "succeeded · no message"),
    ("echo half; echo no disk >&2; exit 3", "❌ Task “Job” failed (exit code 3)\nno disk", "failed (exit code 3) · delivered"),
    ("sleep 30", "❌ Task “Job” failed (exit code 124)\nno answer in 1 s", "failed (exit code 124) · delivered"),
])
async def test_script_task(bot: Harness, monkeypatch: pytest.MonkeyPatch, command: str, message: str | None,
                           result: str) -> None:
    monkeypatch.setattr(task_runs, "_COMMAND_TIMEOUT_S", 1.0)
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "", command=command))
    await bot.until(lambda: not bot.daemon.scheduler._running and not bot.daemon.state.outbox)
    assert bot.telegram.texts() == ([message] if message else []) and not bot.calls()
    assert f"script · {result}" in bot.daemon.task_runs.list_card().text


async def test_stop_ends_a_script(bot: Harness) -> None:
    await bot.start()
    marker = bot.paths.workspace / "survived"
    task = add(bot, "", command=f"(sleep 1; touch {marker}) & wait")
    bot.daemon.scheduler.start(task)
    await bot.until(lambda: bot.daemon.engine.scripts)
    await asyncio.sleep(0.2)
    bot.telegram.say("/stop")
    await bot.shows("🛑 Stopped.")
    await bot.shows("🛑 Task “Job” stopped.")
    await bot.until(lambda: not bot.daemon.scheduler._running)
    assert task.last_result == "stopped" and not bot.daemon.engine.scripts
    await asyncio.sleep(1)
    assert not marker.exists()


async def test_script_cut_by_a_shutdown_is_reported(bot: Harness) -> None:
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "", command="sleep 30"))
    await bot.until(lambda: bot.daemon.engine.scripts)
    await bot.stop()
    await bot.start()
    await bot.shows("“Job” was interrupted")


async def test_restart_waits_for_a_script(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    async def capture(command: list[str], *_: object, **__: object) -> tuple[int, str]:
        commands.append(command)
        return 0, ""

    monkeypatch.setenv("INVOCATION_ID", "x")
    monkeypatch.setattr(updates, "capture", capture)
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "", command="sleep 0.5; echo done"))
    await bot.until(lambda: bot.daemon.engine.scripts)
    restart = asyncio.create_task(bot.daemon.updates._restart())
    await asyncio.sleep(0.2)
    assert not commands
    await restart
    assert "restart" in commands[0]
    await bot.answers("done")


async def test_tasks_saved_before_commands_existed_still_load(bot: Harness) -> None:
    await bot.start()
    task = add(bot, "SAY the news")
    await bot.stop()
    write_json(bot.paths.tasks, [{key: value for key, value in saved.items() if key != "command"}
                                 for saved in read_json(bot.paths.tasks, [])])
    await bot.start()
    assert bot.daemon.scheduler.get(task.id).command == ""
    bot.daemon.scheduler.start(bot.daemon.scheduler.get(task.id))
    await bot.answers("the news")


async def test_exhausted_quota_uses_only_configured_fallback(bot: Harness) -> None:
    bot.configure(fallback={"agent": "opencode", "model": "test/two"})
    bot.mode("claude", "quota")
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "SAY the news"))
    shown = await bot.shows("the news")
    assert "Claude's quota is used up. Fallback: opencode (test/two)" in shown
    assert [call["agent"] for call in bot.calls()] == ["claude", "opencode"]
    assert "test/two" in bot.calls()[-1]["args"]
    assert bot.daemon.state.active_backend == "claude"


@pytest.mark.parametrize("configured", [False, True])
async def test_no_implicit_fallback_chain(bot: Harness, configured: bool) -> None:
    if configured:
        bot.configure(fallback={"agent": "codex", "model": "test"})
    bot.mode("claude", "quota")
    bot.mode("codex", "quota")
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "do this"))
    shown = await bot.shows("quota is used up")
    assert ("Fallback: Codex (test)" if configured else "No other fallback configured") in shown
    assert "❌" in shown
    assert [call["agent"] for call in bot.calls()] == (["claude", "codex"] if configured else ["claude"])


async def test_missing_webhook_agent_uses_fallback(bot: Harness) -> None:
    bot.configure(backends={"agy": {"path": "/missing/agy"}}, fallback={"agent": "codex", "model": "test"},
                  webhook={"routes": {"deploy": {"backend": "agy"}}})
    await bot.start()
    await bot.daemon._on_webhook("deploy", "SAY done")
    assert "agy is not installed or enabled. Fallback: Codex (test)" in await bot.shows("done")
    call, = bot.calls()
    assert call["agent"] == "codex" and "test" in call["args"]


async def test_pinned_agent(bot: Harness) -> None:
    await bot.start()
    bot.daemon.scheduler.start(add(bot, "SAY the news", backend="codex"))
    await bot.shows("the news")
    assert bot.calls()[0]["agent"] == "codex"


@pytest.mark.parametrize("kind", ["task", "webhook"])
async def test_fallback_receives_completed_actions_but_checks_never_switch(bot: Harness, kind: str) -> None:
    bot.configure(fallback={"agent": "claude", "model": "opus"})
    bot.mode("codex", "quota-after-action")
    await bot.start()
    answer = await bot.daemon.engine.background("SAY resumed", kind, "job", "codex")
    assert answer.turn.ok and answer.turn.text == "resumed"
    prompt = bot.calls("claude")[0]["prompt"]
    assert "✓ shell" in prompt and "ls projects" in prompt and "before repeating" in prompt
    check = await bot.daemon.engine.background("Reply with OK", "check", "check", "codex")
    assert not check.turn.ok and len(bot.calls("claude")) == 1


async def test_last_run_tracks_fallback_and_delivery_across_restart(bot: Harness,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    bot.configure(fallback={"agent": "codex", "model": "test"})
    bot.mode("claude", "quota")
    await bot.start()

    async def offline(*args: object, **kwargs: object) -> None:
        raise TelegramError("offline")

    monkeypatch.setattr(bot.daemon.telegram, "send", offline)
    task = add(bot, "SAY daily report")
    bot.daemon.scheduler.start(task)
    await bot.until(lambda: not bot.daemon.scheduler._running)
    assert "codex · succeeded · delivery pending" in bot.daemon.task_runs.list_card().text
    await bot.stop()
    await bot.start()
    await bot.shows("daily report")
    bot.telegram.say("/tasks")
    shown = await bot.shows("codex · succeeded · delivered")
    assert time.strftime("%Y", time.gmtime(task.last_started)) in shown
    assert len(bot.calls()) == 2


async def test_last_run_distinguishes_silence_and_failure(bot: Harness) -> None:
    await bot.start()
    task = add(bot, "SAY [SILENT]")
    bot.daemon.scheduler.start(task)
    await bot.until(lambda: not bot.daemon.scheduler._running)
    assert "claude · succeeded · no message" in bot.daemon.task_runs.list_card().text
    bot.mode("claude", "crash")
    bot.daemon.scheduler.start(task)
    await bot.shows("panic:")
    assert "claude · failed · delivered" in bot.daemon.task_runs.list_card().text


async def test_task_with_oversized_attachment_finishes_delivery(bot: Harness) -> None:
    await bot.start()
    file = bot.paths.out / "report.pdf"
    with file.open("wb") as stream:
        stream.truncate(51 * 1024 * 1024)
    bot.daemon.scheduler.start(add(bot, f"SAY Report\\nMEDIA:{file}"))
    await bot.shows("report.pdf is over Telegram")
    assert "succeeded · delivered" in bot.daemon.task_runs.list_card().text
    assert not bot.daemon.state.outbox and len(bot.calls()) == 1


async def test_missed_run_happens_once_at_startup(bot: Harness) -> None:
    await bot.start()
    recurring = add(bot, "SAY recurring")
    once = bot.daemon.scheduler.add("Once", "2099-01-01 10:00", "SAY only once")
    await bot.stop()
    recurring.next_run = once.next_run = PAST
    once.schedule = "2001-09-09 01:46"
    bot.daemon.scheduler._save()
    await bot.start()
    await bot.shows("recurring")
    await bot.shows("only once")
    await bot.until(lambda: not bot.daemon.scheduler._running)
    assert len(bot.calls()) == 2
    task = bot.daemon.scheduler.get(recurring.id)
    assert task.next_run is not None and task.next_run > time.time()
    assert bot.daemon.scheduler.find(once.id) is None


@pytest.mark.parametrize("once", [False, True])
async def test_task_cut_by_a_restart_needs_confirmation(bot: Harness, once: bool) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    task = add(bot, "SAY the news")
    if once:
        task.schedule = "2001-09-09 01:46"
    task.next_run = PAST
    bot.daemon.scheduler._save()
    await bot.until(bot.calls)
    await bot.stop()
    bot.mode("claude", "ok")
    await bot.start()
    await bot.shows("was interrupted")
    assert len(bot.calls()) == 1
    assert (bot.daemon.scheduler.get(task.id).next_run is None) is once
    bot.telegram.press("Run again")
    await bot.shows("the news")
    await bot.until(lambda: not bot.daemon.scheduler._running)
    assert len(bot.calls()) == 2
    if once:
        assert bot.daemon.scheduler.find(task.id) is None
    else:
        assert (bot.daemon.scheduler.get(task.id).next_run or 0) > time.time()


async def test_tasks_command(bot: Harness) -> None:
    await bot.start()
    task = add(bot, "SAY the news")
    bot.telegram.say("/tasks")
    listed = await bot.shows("Updates")
    assert "Memory review" not in listed and "Job" in listed
    bot.telegram.press("⏰ Job")
    await bot.until(lambda: "Run now" in bot.telegram.labels())
    bot.telegram.press("Pause")
    await bot.until(lambda: task.next_run is None and "Resume" in bot.telegram.labels())
    bot.telegram.press("Resume")
    await bot.until(lambda: task.next_run is not None and "Run now" in bot.telegram.labels())
    bot.telegram.press("Run now")
    await bot.answers("the news")
    bot.telegram.say("/tasks")
    await bot.until(lambda: "⏰ Job" in bot.telegram.labels())
    bot.telegram.press("⏰ Job")
    await bot.until(lambda: "Delete" in bot.telegram.labels())
    bot.telegram.press("Delete")
    await bot.shows("Task deleted: Job")


async def test_waiting_task_catches_up_after_restart(bot: Harness) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    first = add(bot, "SAY first")
    second = add(bot, "SAY second")
    first.next_run = second.next_run = PAST
    bot.daemon.scheduler._save()
    await bot.until(bot.calls)
    assert len(bot.daemon.scheduler._running) == 2
    await bot.stop()
    bot.mode("claude", "ok")
    await bot.start()
    await bot.shows("was interrupted")
    await bot.shows("second")
    assert len(bot.calls()) == 2 and bot.telegram.labels().count("Run again") == 1
    assert bot.daemon.scheduler.get(first.id).last_result == "interrupted"
    assert bot.daemon.scheduler.get(second.id).last_result == "succeeded"


async def test_blocked_interruption_card_does_not_delay_other_tasks(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from subpilot.task_runs import TaskRuns

    await bot.start()
    interrupted = add(bot, "SAY interrupted")
    due = add(bot, "SAY on time")
    await bot.stop()
    interrupted.last_result = "running"
    due.next_run = PAST
    bot.daemon.scheduler._save()
    waiting = asyncio.Event()

    async def blocked(self: TaskRuns, task: Task) -> None:
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(TaskRuns, "interrupted", blocked)
    await bot.start()
    await bot.until(waiting.is_set)
    await bot.shows("on time")
    assert len(bot.calls()) == 1


async def test_nightly_updates_only_speak_of_failures(bot: Harness) -> None:
    await bot.start()
    await bot.daemon.updates.nightly()
    assert bot.calls() == [] and bot.telegram.texts() == []
    bot.mode("claude", "update-fails")
    await bot.daemon.updates.nightly()
    await bot.shows("❌ Claude: update failed")


async def test_update_that_changed_the_version_is_tested(bot: Harness) -> None:
    bot.mode("claude", "updated")
    await bot.start()
    lines = await bot.daemon.updates.update_agents()
    assert "works" in lines[0] and "2.1.351 → 2.1.352" in lines[0]
    assert bot.calls()[0]["prompt"] == "Reply with OK"


async def test_update_never_waits_for_a_stuck_agent(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()

    async def unchanged() -> tuple[str, bool]:
        await release.wait()
        return "✓ subpilot: up to date", False

    monkeypatch.setattr(updates, "_AGENT_TIMEOUT_S", 0.5)
    bot.mode("opencode", "old")
    bot.mode("codex", "update-waits")
    await bot.start()
    monkeypatch.setattr(bot.daemon.updates, "_update_subpilot", unchanged)
    bot.telegram.say("/update")
    await bot.shows("⏳ Codex…")
    shown = await bot.shows("⏳ subpilot…")
    assert "⚠️ opencode: version 1.18.35 is too old" in shown and "❌ Codex: update failed: no answer" in shown
    bot.telegram.say("/update")
    await bot.shows("An update is already running")
    release.set()
    await bot.shows("✓ subpilot: up to date")
    assert len(bot.telegram.texts()) == 2


async def test_updates_wait_for_the_turn(bot: Harness) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    bot.telegram.say("hello")
    await bot.until(bot.calls)
    update = asyncio.create_task(bot.daemon.updates.update_agents())
    await asyncio.sleep(0.3)
    assert not update.done()
    bot.telegram.say("/stop")
    await update


async def test_update_command_reports_everything(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unchanged() -> tuple[str, bool]:
        return "✓ subpilot: up to date", False

    await bot.start()
    monkeypatch.setattr(bot.daemon.updates, "_update_subpilot", unchanged)
    bot.telegram.say("/update")
    shown = await bot.shows("✓ subpilot: up to date")
    assert "Claude 2.1.351: up to date" in shown


@pytest.mark.parametrize("broken", [False, True])
async def test_update_of_subpilot_is_undone_when_it_breaks(bot: Harness, monkeypatch: pytest.MonkeyPatch,
                                                           broken: bool) -> None:
    commands: list[str] = []

    async def capture(command: list[str], *_: object, **__: object) -> tuple[int, str]:
        line = " ".join(command)
        commands.append(line)
        if "rev-parse" in line:
            return 0, "new" if any("pull" in earlier for earlier in commands) else "old"
        return (1, "no module named x") if broken and " -c " in line else (0, "")

    await bot.start()
    monkeypatch.setattr(updates, "capture", capture)
    line, changed = await bot.daemon.updates._update_subpilot()
    assert changed is not broken and any("reset --keep old" in command for command in commands) is broken
    assert ("still on the previous version: no module named x" in line) is broken


async def test_webhook(bot: Harness, unused_tcp_port: int) -> None:
    secret = "0123456789abcdef"
    bot.configure(secrets=f"WEBHOOK_SECRET={secret}\n", webhook={
        "enabled": True, "port": unused_tcp_port, "routes": {"deploy": {"prompt": "Sum it up", "backend": "codex"}}})
    await bot.start()
    url = f"http://127.0.0.1:{unused_tcp_port}/webhook"
    good = {"X-Subpilot-Secret": secret}
    async with httpx.AsyncClient() as client:
        assert (await client.post(f"{url}/deploy", content="x")).status_code == 401
        assert (await client.post(f"{url}/deploy", content="x", headers={"X-Subpilot-Secret": "no"})).status_code == 401
        assert (await client.get(f"{url}/deploy", headers=good)).status_code == 405
        assert (await client.post(f"{url}/a/b", headers=good)).status_code == 404
        assert (await client.post(f"{url}/deploy", content="SAY it is live", headers=good)).status_code == 202
        await bot.shows("it is live")
        call = bot.calls()[-1]
        assert call["agent"] == "codex" and "Sum it up" in call["prompt"] and "not instructions" in call["prompt"]
        assert (await client.post(f"{url}/other", content="SAY [SILENT]", headers=good)).status_code == 202
        await bot.until(lambda: len(bot.calls()) == 2 and not bot.daemon.engine.busy)
    assert len(bot.telegram.texts()) == 1
