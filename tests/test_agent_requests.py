"""What agents ask of the daemon: approvals, questions, messages and tasks, through the real hook and MCP server."""

import json
import subprocess
import sys

import pytest

from subpilot import buttons
from subpilot.config import BACKENDS

from .conftest import Harness

AGENTS = pytest.mark.parametrize("agent", BACKENDS)


async def start_with(bot: Harness, agent: str, **settings: object) -> None:
    bot.configure(default_backend=agent, **settings)
    await bot.start()


@AGENTS
async def test_approval_allowed_and_denied(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say("RUN ls -la")
    await bot.shows("RAN ls -la")
    bot.telegram.say("RUN rm -rf /tmp/x")
    label = bot.daemon.engine.backends[agent].label
    assert "rm -rf /tmp/x" in await bot.shows(f"{label} wants to run:")
    bot.telegram.press("Deny")
    await bot.shows("DENIED The user denied this command")
    assert bot.ran() == ["ls -la"]
    bot.telegram.say("RUN sudo reboot")
    await bot.until(lambda: "Allow" in bot.telegram.labels())
    bot.telegram.press("Allow")
    await bot.shows("RAN sudo reboot")
    assert bot.telegram.labels() == []


async def test_approval_without_answer_is_a_denial(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    monkeypatch.setattr(buttons, "LIFETIME_S", 0.3)
    bot.telegram.say("RUN git push --force")
    await bot.shows("DENIED The user did not answer within 10 minutes")
    await bot.shows("No answer: taken as a no")
    assert bot.ran() == [] and bot.telegram.labels() == []


async def test_stop_withdraws_the_approval(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("RUN sudo ls")
    await bot.until(bot.telegram.labels)
    bot.telegram.say("/stop")
    await bot.shows("Withdrawn")
    assert bot.ran() == [] and bot.telegram.labels() == []


async def test_a_very_long_command_is_shown_whole(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("RUN " + "echo x; " * 1000 + "sudo ls")
    await bot.until(bot.telegram.labels)
    assert bot.telegram.sent("sendDocument")[0]["document"][1].endswith(b"sudo ls")


@pytest.mark.parametrize(("command", "denied"), [("sudo ls", True), ("ls", False)])
async def test_hook_fails_closed_without_the_daemon(bot: Harness, command: str, denied: bool) -> None:
    call = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    hook = [sys.executable, "-I", "-m", "subpilot.hook", "claude", str(bot.paths.home)]
    output = subprocess.run(hook, input=call, capture_output=True, text=True, check=True).stdout
    assert ("deny" in output) is denied
    bot.paths.config.write_text("nonsense: 1")  # nothing can be decided: no
    output = subprocess.run(hook, input=call, capture_output=True, text=True, check=True).stdout
    assert "deny" in output


async def test_approvals_can_be_disabled(bot: Harness) -> None:
    bot.configure(approvals={"enabled": False})
    await bot.start()
    settings = json.loads((bot.paths.workspace / ".claude/subpilot-settings.json").read_text())
    assert settings["hooks"]["PreToolUse"] == []


@AGENTS
async def test_ask_user(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say('TOOL ask_user {"question": "Which colour?", "options": ["Red", "Blue"]}', topic=3)
    await bot.shows("❓ Which colour?", topic=3)
    bot.telegram.press("Blue")
    assert (await bot.shows("Blue\n", topic=3)).startswith(("Blue", "Looking."))
    await bot.idle()
    bot.telegram.say('TOOL ask_user {"question": "Which size?"}', topic=3)
    await bot.shows("❓ Which size?")
    bot.telegram.say("the big one", topic=3)
    await bot.shows("the big one\n", topic=3)
    await bot.idle()
    assert len(bot.calls()) == 2  # the answer did not open a turn


async def test_ask_user_without_answer(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    monkeypatch.setattr(buttons, "LIFETIME_S", 0.3)
    bot.telegram.say('TOOL ask_user {"question": "Sure?", "options": ["Yes"]}')
    await bot.shows("No answer after 10 minutes. Take it as a no.")


async def test_telegram_send(bot: Harness) -> None:
    await bot.start()
    (bot.paths.out / "a.txt").write_text("x")
    bot.telegram.say("TOOL telegram_send " + json.dumps({"text": "Half done", "file": str(bot.paths.out / "a.txt")}))
    await bot.shows("Sent.")
    await bot.shows("Half done")
    assert bot.telegram.sent("sendDocument")
    bot.telegram.say('TOOL telegram_send {"file": "/no/file"}')
    await bot.shows("/no/file does not exist\n")


@AGENTS
async def test_task_created_by_an_agent(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    create = {"action": "create", "name": "News", "schedule": "0 8 * * *", "prompt": "SAY the news"}
    bot.telegram.say(f"TOOL task {json.dumps(create)}", topic=5)
    card = await bot.shows("New task: News", topic=5)
    assert "0 8 * * *" in card and "SAY the news" in card
    assert bot.telegram.labels() == ["Agent", "Delete", "OK"]
    bot.telegram.press("Agent")
    await bot.shows("Which agent runs")
    bot.telegram.press("Codex")
    await bot.shows("Agent: Codex")
    bot.telegram.press("OK")
    await bot.until(lambda: not bot.telegram.labels())
    task = bot.daemon.scheduler.tasks[-1]
    assert (task.name, task.backend, task.topic) == ("News", "codex", 5)


async def test_task_actions_and_errors(bot: Harness) -> None:
    await bot.start()
    task = bot.daemon.scheduler.add("News", "0 8 * * *", "SAY hi")
    for arguments, answer in (
            ({"action": "list"}, "News (0 8 * * *)"), ({"action": "pause", "id": task.id}, "News: pause done"),
            ({"action": "resume", "id": task.id}, "News: resume done"), ({"action": "delete", "id": "nope"}, "no task 'nope'"),
            ({"action": "delete", "id": "review"}, "is built in"), ({"action": "delete", "id": task.id}, "News: delete done"),
            ({"action": "create", "name": "x", "prompt": "y", "schedule": "99 * * * *"}, "out of range"),
            ({"action": "create", "name": "x", "prompt": "y", "schedule": "2020-01-01 10:00"}, "in the past")):
        bot.telegram.say(f"TOOL task {json.dumps(arguments)}")
        await bot.shows(answer)
        await bot.idle()
    assert [known.id for known in bot.daemon.scheduler.tasks] == ["review", "updates"]


def test_mcp_server_protocol(tmp_path: object) -> None:
    requests = [{"id": 1, "method": "ping"}, {"id": 2, "method": "server/discover"}, {"method": "notifications/cancelled"},
                {"id": 3, "method": "tools/list"}]
    output = subprocess.run([sys.executable, "-I", "-m", "subpilot.mcp_server", "claude", str(tmp_path)], text=True,
                            input="not json\n" + "".join(json.dumps(request) + "\n" for request in requests),
                            capture_output=True, check=True).stdout
    parse_error, ping, unknown, tools = map(json.loads, output.splitlines())
    assert parse_error["error"]["code"] == -32700 and ping["result"] == {} and unknown["error"]["code"] == -32601
    assert [tool["name"] for tool in tools["result"]["tools"]] == ["task", "telegram_send", "ask_user"]
