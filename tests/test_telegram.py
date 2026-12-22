"""Messages in and out: files, albums, quotes, long answers, buttons, voice, commands."""

import asyncio
import json
from pathlib import Path

import pytest

from subpilot import buttons, delivery, intake, voice
from subpilot.state import State
from subpilot.telegram import TelegramError

from .conftest import Harness
from .fake_telegram import TOKEN


@pytest.mark.parametrize("album", [False, True])
async def test_restart_before_incoming_is_queued(bot: Harness, monkeypatch: pytest.MonkeyPatch, album: bool) -> None:
    await bot.start()
    monkeypatch.setattr(intake, "ALBUM_WAIT_S", 10)
    await bot.daemon.intake._in_order.acquire()
    if album:
        for content in (b"one", b"two"):
            bot.telegram.say(media_group_id="a", photo=[bot.telegram.file(content)])
    else:
        bot.telegram.say("hello")
    await bot.until(lambda: bot.daemon.state.update_offset and not bot.telegram._updates)
    await bot.stop()
    monkeypatch.setattr(intake, "ALBUM_WAIT_S", 0.1)
    await bot.start()
    await bot.until(bot.calls)
    await bot.idle()
    call, = bot.calls()
    if album:
        assert [Path(line[2:]).read_bytes() for line in call["prompt"].splitlines()
                if line.startswith("- ")] == [b"one", b"two"]
    else:
        assert call["prompt"].endswith("hello")
    assert not bot.daemon.state.incoming


@pytest.mark.parametrize("interrupted", [True, False])
async def test_retry_notice_survives_telegram_failure(bot: Harness, monkeypatch: pytest.MonkeyPatch,
                                                     interrupted: bool) -> None:
    if interrupted:
        bot.mode("claude", "slow")
        await bot.start()
        bot.telegram.say("hello")
        await bot.until(bot.calls)
        await bot.stop()
    else:
        bot.mode("claude", "crash")
    original = bot.telegram._act
    failed = False

    def offline(method: str, params: dict[str, object]) -> object:
        nonlocal failed
        if method == "sendMessage":
            failed = True
            raise ValueError("offline")
        return original(method, params)

    with monkeypatch.context() as patch:
        patch.setattr(bot.telegram, "_act", offline)
        await bot.start()
        if not interrupted:
            bot.telegram.say("hello")
        await bot.until(lambda: failed)
        await bot.stop()
    bot.mode("claude", "ok")
    await bot.start()
    await bot.shows("the answer to “hello” is lost" if interrupted else "panic: something broke")
    assert len(bot.calls()) == 1 and not bot.daemon.state.interrupted and not bot.daemon.state.notices
    bot.telegram.press("🔁 Retry")
    await bot.shows("ECHO hello")


async def test_files_and_albums(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say(caption="look", document=bot.telegram.file(b"data", "../../evil name.txt"))
    await bot.shows("ECHO - ")
    prompt = bot.calls()[0]["prompt"]
    path = Path(prompt.splitlines()[-1].removeprefix("- "))
    assert "look" in prompt and path.parent == bot.paths.inbox and path.read_bytes() == b"data"
    await bot.idle()
    for number in range(3):
        bot.telegram.say(media_group_id="g", photo=[bot.telegram.file(b"small"), bot.telegram.file(f"big{number}".encode())],
                         **({"caption": "three photos"} if number == 0 else {}))
    await bot.until(lambda: len(bot.calls()) == 2)
    prompt = bot.calls()[1]["prompt"]
    files = [Path(line[2:]).read_text() for line in prompt.splitlines() if line.startswith("- ")]
    assert "three photos" in prompt and files == ["big0", "big1", "big2"]


async def test_crashing_incoming_is_not_replayed_forever(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    from subpilot.config import load
    from subpilot.daemon import Daemon
    from subpilot.intake import Intake

    def crash(self: Intake, raw: dict[str, object]) -> None:
        raise RuntimeError("bad update")

    bot.telegram.say("bad")
    with monkeypatch.context() as patch:
        patch.setattr(Intake, "receive", crash)
        for _ in range(2):
            daemon = Daemon(bot.paths, load(bot.paths), bot.telegram)
            with pytest.raises(RuntimeError, match="bad update"):
                await daemon._poll()
            await daemon.telegram.close()
    await bot.start()
    await bot.shows("interrupted twice while receiving “bad”")
    bot.telegram.say("good")
    await bot.shows("ECHO good")
    assert len(bot.calls()) == 1 and not bot.daemon.state.incoming


async def test_repeated_messages_are_dropped_with_their_warning(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    state, saved = bot.daemon.state, []
    state.incoming = [{"message_id": 1, "text": "one", "_replayed": True}, {"message_id": 2, "text": "two", "_replayed": True},
                      {"message_id": 3, "media_group_id": "A", "_replayed": True}, {"message_id": 4, "media_group_id": "A"}]
    monkeypatch.setattr(State, "save", lambda self: saved.append((len(self.incoming), len(self.outbox))))
    for topic, text in bot.daemon.intake.drop_repeated():
        bot.daemon.delivery.answer(topic, text)
    assert saved == [(3, 1), (2, 2)]  # the album received its last part since: it gets another chance
    state.incoming = []


async def test_slow_lists_do_not_hold_the_next_message(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    release = asyncio.Event()

    async def slow(*_: object, **__: object) -> dict[str, str]:
        await release.wait()
        return {}

    monkeypatch.setattr(bot.daemon.engine.backends["claude"], "models", slow)
    monkeypatch.setattr(bot.daemon.engine.backends["claude"], "usage", slow)
    for text in ("/model", "/status", "/usage", "hello"):
        bot.telegram.say(text)
    await bot.shows("ECHO hello")
    release.set()
    await bot.shows("model: its default")
    await bot.shows("default model")
    await bot.shows("Usage")


async def test_reply_quotes_the_message(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("why?", reply_to_message={"text": "The server is down"})
    await bot.shows("ECHO why?")
    assert '[Replying to: "The server is down"]\nwhy?' in bot.calls()[0]["prompt"]


async def test_reply_to_a_photo_brings_the_photo(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("what is this?", reply_to_message={"photo": [bot.telegram.file(b"pixels")]})
    await bot.shows("ECHO - ")
    prompt = bot.calls()[0]["prompt"]
    assert "what is this?" in prompt and Path(prompt.splitlines()[-1][2:]).read_bytes() == b"pixels"


async def test_server_errors_of_telegram_are_retried(bot: Harness) -> None:
    await bot.start()
    bot.telegram.server_errors = 1
    await bot.daemon.telegram.send(0, "hello")
    assert bot.telegram.texts() == ["hello"] and bot.telegram.server_errors == 0


@pytest.mark.parametrize("restart", [False, True])
async def test_retry_only_undelivered_answer(bot: Harness, monkeypatch: pytest.MonkeyPatch, restart: bool) -> None:
    if not restart:
        monkeypatch.setattr(delivery, "RETRY_S", 0.1)
    await bot.start()
    send = bot.daemon.telegram.send
    failed = False

    async def offline(topic: int, text: str, reply_to: int | None = None, silent: bool = False) -> list[int]:
        nonlocal failed
        if "last part" in text and not failed:
            failed = True
            raise TelegramError("offline")
        return await send(topic, text, reply_to)

    bot.telegram.refuse_rich = True
    monkeypatch.setattr(bot.daemon.telegram, "send", offline)
    bot.telegram.say("SAY first part\\n" + "x" * 3790 + "\\nlast part")
    await bot.until(lambda: failed)
    if restart:
        await bot.stop()
        await bot.start()
    await bot.shows("last part")
    assert sum("first part" in text for text in bot.telegram.texts()) == 1
    assert len(bot.calls()) == 1 and not bot.telegram.labels()
    assert not bot.daemon.state.outbox and not bot.daemon.state.pending


async def test_unreadable_message(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say(poll={"question": "?"})
    await bot.shows("I cannot read this kind of message")
    assert bot.calls() == []


@pytest.mark.parametrize(("agent", "transcript", "expected"), [
    ("agy", "unused", "listen to the attached audio"), ("claude", "buy milk", "buy milk"),
    ("claude", "", "not transcribed")])
async def test_voice_notes(bot: Harness, monkeypatch: pytest.MonkeyPatch, agent: str, transcript: str,
                           expected: str) -> None:
    async def transcribe(path: Path, model: str) -> str:
        return transcript

    async def speak(text: str, name: str, directory: Path) -> Path:
        path = directory / "voice.mp3"
        path.write_bytes(b"mp3")
        return path

    monkeypatch.setattr(voice, "transcribe", transcribe)
    monkeypatch.setattr(voice, "speak", speak)
    bot.configure(default_backend=agent, voice={"replies": "mirror"})
    await bot.start()
    bot.telegram.say(voice=bot.telegram.file(b"ogg"))
    await bot.until(lambda: bot.telegram.sent("sendVoice"))
    prompt = bot.calls()[0]["prompt"]
    assert expected in prompt and (".ogg" in prompt) is (expected != "buy milk")
    bot.telegram.say("typed")
    await bot.shows("ECHO typed")
    await bot.idle()
    assert len(bot.telegram.sent("sendVoice")) == 1


async def test_answer_with_files(bot: Harness) -> None:
    await bot.start()
    bot.paths.out.mkdir(exist_ok=True)
    for name in ("chart.png", "report.pdf"):
        (bot.paths.out / name).write_bytes(b"x")
    bot.telegram.say(f"SAY Here:\\nMEDIA:{bot.paths.out}/chart.png\\nMEDIA:{bot.paths.out}/report.pdf\\nMEDIA:/no/file.txt")
    await bot.shows("/no/file.txt does not exist")
    assert "MEDIA" not in await bot.shows("Here:")
    assert bot.telegram.sent("sendPhoto")[0]["photo"] == ("chart.png", b"x")
    assert bot.telegram.sent("sendDocument")[0]["document"] == ("report.pdf", b"x")


@pytest.mark.parametrize("refused", [False, True])
async def test_long_answers_are_rich_or_split_and_very_long_ones_attached(bot: Harness, refused: bool) -> None:
    await bot.start()
    bot.telegram.refuse_rich = refused
    bot.telegram.say("SAY " + "\\n".join(["word " * 20] * 60))
    await bot.until(lambda: len(bot.telegram.messages) == (2 if refused else 1))
    sent = bot.telegram.sent("sendMessage")
    assert len(sent) == (2 if refused else 0) and all(len(message["text"]) <= 4096 for message in sent)
    bot.telegram.say("SAY " + "x" * 20_000)
    await bot.shows("the whole answer is in the attached file")
    await bot.until(lambda: bot.telegram.sent("sendDocument"))
    assert len(bot.telegram.sent("sendDocument")[0]["document"][1]) == 20_000


async def test_a_table_is_sent_as_a_rich_message_and_can_be_quoted(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("SAY | a | b |\\n|---|--:|\\n| 1 | **2** |")
    await bot.shows("a")
    message, = bot.telegram.sent("sendRichMessage")
    assert '<td align="right"><b>2</b></td>' in message["rich_message"]["html"] and not bot.telegram.sent("sendMessage")
    table = {"type": "table", "cells": [[{"text": "a"}, {"text": ["b", {"type": "bold", "text": "c"}]}], [{"text": "1"}, {"text": "2"}]]}
    bot.telegram.say("why?", reply_to_message={"rich_message": {"blocks": [{"type": "paragraph", "text": "Prices"}, table]}})
    await bot.shows("ECHO why?")
    assert '[Replying to: "Prices\na | bc\n1 | 2"]' in bot.calls()[-1]["prompt"]


async def test_refused_html_falls_back_to_plain_text(bot: Harness) -> None:
    await bot.start()
    bot.telegram.refuse_html = True
    bot.telegram.say("SAY **bold**")
    await bot.shows("**bold**")


async def test_buttons_expire(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    monkeypatch.setattr(buttons, "LIFETIME_S", 0.3)
    bot.telegram.say("/backend")
    await bot.shows("Agent: Claude")
    assert bot.telegram.labels()
    await bot.until(lambda: not bot.telegram.labels())
    assert bot.daemon.state.keyboards == []


async def test_buttons_of_a_previous_run_are_removed(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("/backend")
    await bot.until(bot.telegram.labels)
    await bot.stop()
    await bot.start()
    await bot.until(lambda: not bot.telegram.labels())


async def test_callback_data_is_short(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("/effort")
    await bot.until(bot.telegram.labels)
    data = [button["callback_data"] for message in bot.telegram.messages for button in bot.telegram.buttons(message)]
    assert all(len(item.encode()) <= 64 for item in data)


def skill(bot: Harness, name: str) -> None:
    directory = bot.paths.skills / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Does {name}\n---\nSteps.\n")


async def test_menu_follows_the_agent_and_the_skills(bot: Harness) -> None:
    skill(bot, "Morning-News")
    await bot.start()

    def menu() -> dict[str, str]:
        return {entry["command"]: entry["description"] for entry in bot.telegram.sent("setMyCommands")[-1]["commands"]}

    assert {"backend", "code_review", "morning_news"} <= menu().keys()
    assert menu()["morning_news"] == "Does Morning-News"
    bot.telegram.say("/backend agy")
    await bot.until(lambda: "boost" in menu())
    assert "code_review" not in menu()


async def test_forwarded_commands_and_skills(bot: Harness) -> None:
    skill(bot, "morning-news")
    await bot.start()
    bot.telegram.say("hi")
    await bot.shows("ECHO hi")
    await bot.idle()
    bot.telegram.say("/code_review the last commit")
    await bot.shows("ECHO /code-review the last commit")
    assert bot.calls()[-1]["prompt"] == "/code-review the last commit"
    await bot.idle()
    bot.telegram.say("/morning_news today")
    await bot.shows("ECHO /morning-news today")
    await bot.idle()
    bot.telegram.say("/backend codex")
    bot.telegram.say("/goal ship it")
    await bot.shows("ECHO Work on this goal")
    await bot.idle()
    bot.telegram.say("/morning_news today")
    await bot.shows("ECHO Use the skill morning-news. today")


@pytest.mark.parametrize("command", ["/config", "/permissions", "/plugin", "/schedule"])
async def test_settings_of_the_agents_are_refused(bot: Harness, command: str) -> None:
    await bot.start()
    bot.telegram.say(command)
    await bot.shows(f"{command} is not available")
    assert bot.calls() == []


@pytest.mark.parametrize(("agent", "tokens", "percent"), [
    ("claude", "≈ 6,000 tokens free", "25%"), ("agy", "≈ 3,500 tokens", ""),
    ("opencode", "12,000 tokens free", "50%"), ("codex", "1,000 tokens free", "90%")])
async def test_context_is_scoped_to_the_topic_and_agent(bot: Harness, monkeypatch: pytest.MonkeyPatch,
                                                      agent: str, tokens: str, percent: str) -> None:
    bot.configure(default_backend=agent)
    monkeypatch.setenv("CODEX_HOME", str(bot.paths.home))
    await bot.start()
    bot.telegram.say("hi", topic=2)
    await bot.shows("ECHO hi")
    await bot.idle()
    if agent == "codex":
        session = bot.daemon.state.topic(2).current.sessions[agent].id
        directory = bot.paths.home / "sessions/2026/12/18"
        directory.mkdir(parents=True)
        (directory / f"rollout-date-{session}.jsonl").write_text(json.dumps({
            "type": "event_msg", "payload": {"type": "token_count", "info": {
                "model_context_window": 10000, "last_token_usage": {"total_tokens": 9000},
                "total_token_usage": {"total_tokens": 50000}}}}) + "\n")
    await bot.stop()
    await bot.start()
    bot.telegram.say("/context", topic=2)
    text = await bot.shows("Context", topic=2, timeout=3)
    details = text.splitlines()[1:]
    assert details[-1] == tokens
    if percent:
        assert len(details) == 2 and percent in details[0]
    else:
        assert details == [tokens]
    assert ("Compact" in bot.telegram.labels()) == (agent in ("agy", "claude"))
    bot.telegram.say("/context", topic=3)
    await bot.shows("No session", topic=3)
    bot.telegram.press("New conversation")
    await bot.until(lambda: not bot.daemon.state.topic(2).current.sessions)
    assert len(bot.calls()) == 1


async def test_context_uses_only_the_last_step_when_opencode_has_no_api(bot: Harness) -> None:
    bot.configure(default_backend="opencode")
    bot.mode("opencode", "no-context")
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    bot.telegram.say("/context")
    text = await bot.shows("≈ 15 tokens")
    assert "%" not in text and len(bot.calls()) == 1


async def test_context_ignores_buttons_for_a_previous_agent(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("hi")
    await bot.shows("ECHO hi")
    bot.telegram.say("/context")
    await bot.shows("Context", timeout=3)
    bot.telegram.say("/backend agy")
    await bot.shows("Antigravity answers")
    bot.telegram.press("Compact")
    await bot.shows("Session changed")
    assert len(bot.calls()) == 1


async def test_context_compact_is_native_and_clears_the_old_estimate(bot: Harness) -> None:
    bot.configure(default_backend="agy")
    await bot.start()
    bot.telegram.say("hi")
    await bot.shows("ECHO hi")
    bot.telegram.say("/context")
    await bot.shows("Context", timeout=3)
    bot.telegram.press("Compact")
    await bot.shows("Conversation compacted.")
    assert bot.calls()[-1]["prompt"] == "/compact"
    bot.telegram.say("/context")
    await bot.shows("Occupancy unavailable")


async def test_usage_shows_used_quota_and_refreshes_in_place(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("hi")
    await bot.shows("ECHO hi")
    await bot.idle()
    await bot.stop()
    await bot.start()
    bot.telegram.say("/usage", topic=3)
    text = await bot.shows("Usage", topic=3, timeout=3)
    assert all(label in text for label in ("Claude", "Antigravity", "opencode", "Codex", "last report"))
    assert all(percent in text for percent in ("42%", "27%", "35%", "68%", " 0%"))
    assert text.count("01:00") == 3 and "███████░░░" in text
    previous = list(bot.telegram.messages)
    bot.mode("agy", "bad-usage")
    bot.mode("opencode", "no-go")
    bot.telegram.press("↻ Refresh")
    updated = await bot.shows("Quota unavailable", topic=3)
    assert updated.count("Quota unavailable") == 2 and "68%" in updated and "100%" not in updated
    assert list(bot.telegram.messages) == previous and "↻ Refresh" in bot.telegram.labels()
    assert len(bot.calls()) == 1


async def test_information_commands(bot: Harness) -> None:
    skill(bot, "morning-news")
    bot.configure(mcp_servers={"mail": {"url": "https://mail.example/mcp", "agents": ["agy"]}})
    await bot.start()
    bot.telegram.say("hi")
    await bot.shows("ECHO hi")
    await bot.idle()
    bot.telegram.say("/status")
    assert "5 h 58% left" in await bot.shows("Queue: 0")
    bot.telegram.say("/skills")
    await bot.shows("/morning_news Does morning-news")
    bot.telegram.say("/mcp")
    await bot.shows("mail: agy")
    bot.telegram.say("/help")
    await bot.shows("/compact")
    bot.telegram.say("/doctor")
    report = await bot.shows("the daemon is running")
    assert "Claude 2.1.351, logged in" in report
    bot.telegram.say("/backend agy")
    bot.telegram.say("/status")
    await bot.shows("Gemini: weekly 73% left")


@pytest.mark.parametrize(("agent", "labels", "chosen"), [
    ("claude", ["default", "Opus 5.5", "Opus 5"], "claude-opus-5"), ("codex", ["default", "GPT X"], "gpt-x"),
    ("agy", ["default", "Gemini 3.8 Flash"], "gemini-3.8-flash")])
async def test_models_come_from_the_cli(bot: Harness, agent: str, labels: list[str], chosen: str) -> None:
    bot.configure(default_backend=agent)
    await bot.start()
    bot.telegram.say("/model")
    await bot.shows("model: its default")
    assert bot.telegram.labels() == labels
    bot.telegram.press(labels[-1])
    await bot.shows(f"model: {chosen}")
    assert not bot.calls()


async def test_agy_groups_variants_before_the_menu_limit_and_applies_effort(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("subpilot.commands._MODEL_BUTTONS", 4)
    bot.configure(default_backend="agy", backends={"agy": {"model": "gemini-test-high"}})
    bot.mode("agy", "variants")
    await bot.start()
    bot.telegram.say("/model")
    assert await bot.shows("model: gemini-test") == "Antigravity's model: gemini-test"
    assert bot.telegram.labels() == ["default", "Gemini Plus", "Gemini Test", "gemini-next", "Orchestrator"]
    bot.telegram.press("Gemini Plus")
    await bot.shows("model: gemini-plus")
    bot.telegram.say("/effort xhigh")
    bot.telegram.say("first")
    await bot.shows("ECHO first")
    await bot.idle()
    bot.telegram.say("/effort default")
    bot.telegram.say("second")
    await bot.shows("ECHO second")
    args = [call["args"] for call in bot.calls()]
    assert [a[a.index("--model") + 1] for a in args] == ["gemini-plus-xhigh", "gemini-plus-medium"]
    assert all("--effort" not in a for a in args)


async def test_agy_model_columns_and_last_good_menu(bot: Harness) -> None:
    bot.configure(default_backend="agy")
    bot.mode("agy", "columns")
    await bot.start()
    bot.telegram.say("/model")
    await bot.shows("model: its default")
    assert bot.telegram.labels() == ["default", "Gemini Test", "gemini-next"]
    bot.mode("agy", "empty")
    await bot.daemon.engine.backends["agy"].models(fresh=True)
    bot.telegram.say("/model")
    await bot.shows("Last known models")
    bot.telegram.press("Gemini Test")
    await bot.shows("model: gemini-test")
    assert not bot.calls()


async def test_agy_model_suggestions_do_not_restrict_manual_selection(bot: Harness) -> None:
    bot.configure(default_backend="agy")
    bot.mode("agy", "empty")
    await bot.start()
    bot.telegram.say("/model")
    await bot.shows("model: its default")
    assert len(bot.telegram.labels()) == 4
    bot.telegram.press("Gemini 4 Hydrogen")
    assert await bot.shows("model: gemini-4-hydrogen") == "Antigravity's model: gemini-4-hydrogen"
    bot.telegram.say("/model gemini-new")
    await bot.shows("model: gemini-new")


async def test_model_and_retry(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("/model nonsense")
    await bot.shows("Claude has no model nonsense")
    bot.telegram.say("/model claude-opus-5-5")
    await bot.shows("Claude's model: claude-opus-5-5")
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    await bot.idle()
    bot.telegram.say("/retry")
    await bot.until(lambda: len(bot.calls()) == 2)
    assert "claude-opus-5-5" in bot.calls()[1]["args"] and bot.calls()[1]["prompt"].endswith("hello")


async def test_the_token_never_shows_in_errors(bot: Harness, caplog: pytest.LogCaptureFixture) -> None:
    await bot.start()

    def refuse(method: str, params: object) -> None:
        raise ValueError(f"https://api.telegram.org/bot{TOKEN}/{method}")

    bot.telegram._act = refuse  # type: ignore[method-assign]
    await bot.daemon.telegram.typing(0)
    with pytest.raises(Exception) as raised:
        await bot.daemon.telegram.send(0, "hello")
    assert TOKEN not in str(raised.value) and TOKEN not in caplog.text


async def test_old_inbox_files_are_deleted(bot: Harness) -> None:
    import os

    bot.paths.inbox.mkdir(parents=True)
    for name, age in (("old", 31), ("new", 29)):
        (bot.paths.inbox / name).write_text("x")
        stamp = (bot.paths.inbox / name).stat().st_mtime - age * 86400
        os.utime(bot.paths.inbox / name, (stamp, stamp))
    await bot.start()
    assert [file.name for file in bot.paths.inbox.iterdir()] == ["new"]


async def test_state_survives_a_restart(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("/effort high")
    bot.telegram.say("/backend codex")
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    await bot.idle()
    await bot.stop()
    await bot.start()
    bot.telegram.say("again")
    await bot.shows("ECHO again")
    first, second = bot.calls()
    assert second["agent"] == "codex" and first["session"] is None and second["session"]
    assert 'model_reasoning_effort="high"' in second["args"]
    assert json.loads(bot.paths.state.read_text())["active_backend"] == "codex"
