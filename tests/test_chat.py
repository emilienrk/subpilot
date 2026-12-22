"""Whole turns: from a Telegram message to the answer, for each agent."""

import pytest

from subpilot.config import BACKENDS
from subpilot.state import PAST_CONVERSATIONS, Topic

from .conftest import Harness
from .fake_telegram import USER

AGENTS = pytest.mark.parametrize("agent", BACKENDS)


async def start_with(bot: Harness, agent: str, **settings: object) -> None:
    bot.configure(default_backend=agent, **settings)
    await bot.start()


@AGENTS
async def test_answers_then_resumes_the_same_session(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    await bot.idle()
    assert bot.telegram.texts() == ["ECHO hello"] and bot.telegram.sent("sendChatAction")
    assert not bot.telegram.sent("setMessageReaction")
    bot.telegram.say("again")
    await bot.shows("ECHO again")
    first, second = bot.calls()
    session = bot.daemon.state.topic(0).current.sessions[agent].id
    assert first["session"] is None and second["session"] == session
    assert first["cwd"] == str(bot.paths.workspace)
    # One line of context, and nothing more, when nothing changed.
    assert second["prompt"].splitlines()[2:] == ["again"]


@AGENTS
async def test_secrets_do_not_reach_the_agent(bot: Harness, agent: str) -> None:
    bot.configure(default_backend=agent, secrets="PASSED_API_KEY=yes\n", env_passthrough=["PASSED_API_KEY"])
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    env = bot.calls()[0]["env"]
    assert "leak" not in env.values() and "CLAUDECODE" not in env
    assert env["PASSED_API_KEY"] == "yes"


@AGENTS
async def test_quota_offers_the_other_agents(bot: Harness, agent: str) -> None:
    bot.mode(agent, "quota")
    await start_with(bot, agent)
    bot.telegram.say("hello")
    await bot.shows("quota is used up")
    labels = bot.telegram.labels()
    assert len(labels) == 3
    bot.telegram.press(labels[0])
    await bot.shows("ECHO hello")
    assert bot.daemon.state.active_backend != agent
    assert bot.telegram.labels() == []


@pytest.mark.parametrize("agent", ["claude", "codex"])
async def test_lost_session_starts_again_with_the_recent_exchanges(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say("my cat is called Pixel")
    await bot.shows("ECHO my cat")
    await bot.idle()
    bot.mode(agent, "lost")
    bot.telegram.say("what is its name?")
    assert "♻️" in await bot.shows("ECHO what is its name?")
    last = bot.calls()[-1]
    assert last["session"] is None and "my cat is called Pixel" in last["prompt"]


async def test_agy_compacts_a_saturated_conversation(bot: Harness) -> None:
    await start_with(bot, "agy")
    bot.telegram.say("one")
    await bot.shows("ECHO one")
    await bot.idle()
    bot.mode("agy", "saturated")
    bot.telegram.say("two")
    assert "♻️" not in await bot.shows("ECHO two")
    assert [call["prompt"].splitlines()[-1] for call in bot.calls()] == ["one", "two", "/compact", "two"]
    await bot.idle()
    bot.telegram.say("/compact")
    await bot.shows("Conversation compacted.")


async def test_agy_replaces_a_conversation_that_stays_saturated(bot: Harness) -> None:
    await start_with(bot, "agy")
    bot.telegram.say("one")
    await bot.shows("ECHO one")
    await bot.idle()
    bot.mode("agy", "saturated-for-ever")
    bot.telegram.say("two")
    assert "♻️" in await bot.shows("ECHO two")
    assert bot.calls()[-1]["session"] is None


@pytest.mark.parametrize(("mode", "answer"), [
    ("capacity-once", "ECHO hello"), ("stale-error", "the answer is there"), ("thought", "The answer."),
    ("thought-glued", "ECHO Your last message")])
async def test_agy_quirks(bot: Harness, mode: str, answer: str) -> None:
    bot.mode("agy", mode)
    await start_with(bot, "agy")
    bot.telegram.say("hello")
    assert "Let me think" not in await bot.shows(answer)


async def test_transient_error_is_retried_once(bot: Harness) -> None:
    bot.mode("claude", "overloaded")
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    assert len(bot.calls()) == 2


@AGENTS
async def test_failure_shows_the_output_and_a_retry_button(bot: Harness, agent: str) -> None:
    bot.mode(agent, "crash")
    await start_with(bot, agent)
    bot.telegram.say("hello")
    await bot.shows("panic: something broke")
    await bot.idle()
    bot.mode(agent, "ok")
    bot.telegram.press("🔁 Retry")
    await bot.shows("ECHO hello")


async def test_missing_cli_is_not_selected_or_offered(bot: Harness) -> None:
    bot.configure(backends={"claude": {"path": "/nowhere/claude"}})
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    assert bot.calls()[0]["agent"] == "agy"
    bot.telegram.say("/backend")
    await bot.shows("Agent: Antigravity")
    assert bot.telegram.labels() == ["Antigravity", "opencode", "Codex"]
    (bot.fakes / "agy").unlink()
    bot.telegram.say("again")
    await bot.shows("ECHO again")
    assert bot.calls()[-1]["agent"] == "opencode"


async def test_install_first_agent_while_daemon_is_running(bot: Harness) -> None:
    for agent in BACKENDS:
        (bot.fakes / agent).chmod(0o600)
    await bot.start()
    bot.telegram.say("hi")
    bot.telegram.say("/login")
    await bot.until(lambda: sum("Install one of:" in text for text in bot.telegram.texts()) == 2)
    assert not bot.calls()
    (bot.fakes / "codex").chmod(0o700)
    bot.telegram.say("now")
    await bot.shows("ECHO now")
    assert bot.calls()[0]["agent"] == "codex"


async def test_a_cli_that_is_too_old_is_explained(bot: Harness) -> None:
    (bot.fakes / "opencode").write_text("#!/bin/sh\n[ $1 = --version ] && echo 1.18.35 || { echo Unknown argument; exit 1; }\n")
    await start_with(bot, "opencode")
    bot.telegram.say("hello")
    assert "version 1.18.35 is too old, subpilot needs version 2" in await bot.shows("Unknown argument")


async def test_message_during_a_turn_is_given_to_claude_live(bot: Harness) -> None:
    bot.mode("claude", "steer")
    await bot.start()
    bot.telegram.say("first")
    await bot.until(bot.calls)
    bot.telegram.say("second")
    await bot.shows("ECHO first ALSO second")
    await bot.idle()
    assert len(bot.calls()) == 1


@pytest.mark.parametrize("agent", ["agy", "opencode", "codex"])
async def test_message_during_a_turn_pauses_then_resumes(bot: Harness, agent: str) -> None:
    bot.mode(agent, "steer")
    await start_with(bot, agent)
    bot.telegram.say("first")
    await bot.until(bot.calls)
    bot.telegram.say("second")
    shown = await bot.shows("ECHO second")
    assert "Looking." in shown  # what it said before the pause is kept
    first, second = bot.calls()
    assert second["session"] and second["session"] == bot.daemon.state.topic(0).current.sessions[agent].id
    assert "while you were working" in second["prompt"] and "first" not in second["prompt"]
    assert first["session"] is None


async def test_stop_kills_the_turn_and_empties_the_queue(bot: Harness) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    bot.telegram.say("first")
    await bot.until(lambda: bot.calls() and bot.daemon.engine.current and bot.daemon.engine.current.run.step)
    process = bot.daemon.engine.current.run.process  # type: ignore[union-attr]
    bot.telegram.say("other topic", topic=7)
    await bot.until(lambda: bot.daemon.engine.queue)
    bot.telegram.say("/stop")
    await bot.shows("🛑 Stopped. 1 queued message(s) dropped.")
    await bot.idle()
    assert process is not None and process.returncode is not None
    assert len(bot.calls()) == 1 and bot.daemon.state.pending == []


async def test_timeout_stops_the_agent(bot: Harness) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    bot.daemon.config.turn_timeout_minutes = 0.02  # type: ignore[assignment]
    bot.telegram.say("hello")
    await bot.shows("was stopped")
    assert "🔁 Retry" in bot.telegram.labels()


async def test_a_child_holding_stdout_does_not_hold_the_turn(bot: Harness) -> None:
    bot.mode("claude", "child")
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello", timeout=5)


async def test_opencode_does_not_wait_for_a_background_shell(bot: Harness) -> None:
    bot.mode("opencode", "background")
    await start_with(bot, "opencode")
    bot.telegram.say("hello")
    await bot.shows("ECHO hello", timeout=5)


async def test_effort_and_model_of_each_agent(bot: Harness) -> None:
    bot.configure(effort="low", backends={
        "claude": {"model": "opus"}, "agy": {"model": "gemini-3.8-flash-high"}, "opencode": {"model": "test/one"},
        "codex": {"model": "gpt", "extra_args": ["--extra"]}})
    await bot.start()
    for number, agent in enumerate(BACKENDS):
        bot.telegram.say(f"/backend {agent}")
        bot.telegram.say(f"hello {number}")
        await bot.shows(f"ECHO hello {number}")
        await bot.idle()
    arguments = {call["agent"]: " ".join(call["args"]) for call in bot.calls()}
    assert "--model opus --effort low" in arguments["claude"]
    assert "--model gemini-3.8-flash-low" in arguments["agy"] and "--effort" not in arguments["agy"]
    assert "--model test/one#low" in arguments["opencode"]
    assert '-m gpt -c model_reasoning_effort="low" --extra' in arguments["codex"]


async def test_opencode_drops_an_effort_the_model_does_not_have(bot: Harness) -> None:
    bot.mode("opencode", "no-variant")
    await start_with(bot, "opencode", effort="max", backends={"opencode": {"model": "test/one"}})
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    assert "test/one" in bot.calls()[-1]["args"]


async def test_changing_agent_hands_over_the_raw_exchanges(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("my cat is called Pixel")
    await bot.shows("ECHO my cat")
    bot.telegram.say("/backend")
    await bot.shows("Agent: Claude")
    bot.telegram.press("Codex")
    await bot.shows("Codex answers from now on")
    bot.telegram.say("hello codex")
    await bot.shows("ECHO hello codex")
    await bot.idle()
    assert "User: my cat is called Pixel\nclaude: ECHO my cat is called Pixel" in bot.calls()[-1]["prompt"]
    # Back to the first one: only what it missed.
    bot.telegram.say("/backend claude")
    bot.telegram.say("hello claude")
    await bot.shows("ECHO hello claude")
    prompt = bot.calls()[-1]["prompt"]
    assert "hello codex" in prompt and "Pixel" not in prompt


async def test_each_topic_is_its_own_conversation(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("in one", topic=1)
    await bot.shows("ECHO in one", topic=1)
    bot.telegram.say("in two", topic=2)
    await bot.shows("ECHO in two", topic=2)
    assert [call["session"] for call in bot.calls()] == [None, None]
    assert "in one" not in bot.calls()[1]["prompt"]


async def test_handoff_reads_uncut_exchanges_beyond_history_tail(bot: Harness) -> None:
    from subpilot.history import Exchange

    await bot.start()
    identifier = bot.daemon.state.topic(0).current.id
    for i in range(9):
        bot.daemon.history.append(Exchange(i, "chat", 0, "claude", f"request {i}", "x" * 3000, identifier))
    bot.daemon.history.append(Exchange(10, "chat", 2, "agy", "unrelated", "x" * 4_100_000, "elsewhere"))
    bot.telegram.say("/backend codex")
    bot.telegram.say("continue")
    await bot.shows("ECHO continue")
    prompt = bot.calls()[0]["prompt"]
    assert prompt.count("x" * 3000) == 9 and "request 0" in prompt and "unrelated" not in prompt


async def test_overflow_gives_latest_and_complete_transcript(bot: Harness) -> None:
    from subpilot.history import Exchange

    await bot.start()
    identifier = bot.daemon.state.topic(0).current.id
    for i in range(3):
        bot.daemon.history.append(Exchange(i, "chat", 0, "claude", f"request {i}", "x" * 20000, identifier))
    bot.telegram.say("/backend codex")
    bot.telegram.say("continue")
    await bot.shows("ECHO continue")
    prompt = bot.calls()[0]["prompt"]
    transcript = bot.paths.home / "conversations" / f"{identifier}.txt"
    assert "beginning is omitted" in prompt and str(transcript) in prompt
    assert "request 0" not in prompt and prompt.count("x" * 20000) == 2
    assert transcript.read_text().count("x" * 20000) == 3 and transcript.stat().st_mode & 0o777 == 0o600


async def test_new_and_conv(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("about cats")
    await bot.shows("ECHO about cats")
    await bot.idle()
    cats = bot.daemon.state.topic(0).current
    bot.telegram.say("/new about dogs")
    await bot.shows("ECHO about dogs")
    await bot.idle()
    assert "cats" not in bot.calls()[-1]["prompt"] and bot.calls()[-1]["session"] is None
    bot.telegram.say("/conv")
    await bot.shows("Go back to:")
    bot.telegram.press(next(label for label in bot.telegram.labels() if "cats" in label))
    await bot.shows("Back to:")
    bot.telegram.say("more")
    await bot.shows("ECHO more")
    assert bot.calls()[-1]["session"] == cats.sessions["claude"].id
    await bot.idle()
    await bot.stop()
    await bot.start()
    bot.telegram.say("/backend codex")
    bot.telegram.say("continue")
    await bot.shows("ECHO continue")
    prompt = bot.calls()[-1]["prompt"]
    assert "about cats" in prompt and "dogs" not in prompt


async def test_new_while_running_keeps_turn_and_retry_separate(bot: Harness) -> None:
    bot.mode("claude", "steer")
    await bot.start()
    bot.telegram.say("old")
    await bot.until(bot.calls)
    bot.telegram.say("/new")
    await bot.shows("New conversation.")
    bot.telegram.say("/retry")
    await bot.shows("nothing to run again")
    bot.telegram.say("fresh")
    await bot.until(lambda: bot.daemon.engine.queue)
    bot.mode("claude", "ok")
    await bot.shows("ECHO fresh")
    await bot.idle()
    first, second = bot.calls()
    assert "old" in first["prompt"] and "old" not in second["prompt"] and second["session"] is None
    bot.telegram.say("/conv")
    await bot.shows("Go back to:")
    bot.telegram.press(next(label for label in bot.telegram.labels() if "old" in label))
    await bot.shows("Back to: old")
    bot.telegram.say("/retry")
    await bot.until(lambda: len(bot.calls()) == 3)
    assert bot.calls()[-1]["prompt"].endswith("old")


def test_resume_oldest_at_capacity() -> None:
    topic = Topic()
    for number in range(PAST_CONVERSATIONS):
        topic.current.title = str(number)
        topic.start_conversation()
    topic.current.title = "newest"
    oldest = topic.past[-1]
    topic.resume(oldest)
    assert topic.current is oldest and topic.past[0].title == "newest"
    assert len(topic.past) == PAST_CONVERSATIONS


@pytest.mark.parametrize(("agent", "forks"), [("claude", True), ("opencode", True), ("agy", False), ("codex", False)])
async def test_btw_answers_during_the_turn(bot: Harness, agent: str, forks: bool) -> None:
    await start_with(bot, agent)
    bot.telegram.say("my cat is called Pixel")
    await bot.shows("ECHO my cat")
    await bot.idle()
    bot.mode(agent, "steer")
    bot.telegram.say("long work")
    await bot.until(lambda: len(bot.calls()) == 2)
    bot.mode(agent, "ok")
    bot.telegram.say("/btw which cat?")
    await bot.answers("ECHO which cat?")
    side = next(call for call in bot.calls() if "which cat?" in call["prompt"])
    assert bool(side.get("fork")) is forks and bool(side["session"]) is forks
    assert ("Pixel" in side["prompt"]) is not forks
    assert bot.daemon.engine.current is not None


def quoted(bot: Harness, answer: str) -> int | None:
    message = next(m for m in bot.telegram.messages.values() if answer in m.get("text", ""))
    return (message.get("reply_parameters") or {}).get("message_id")


async def test_only_an_ambiguous_answer_quotes_its_message(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    assert quoted(bot, "ECHO hello") is None
    await bot.idle()
    bot.mode("claude", "steer")
    bot.telegram.say("long work")
    await bot.until(lambda: len(bot.calls()) == 2)
    bot.mode("claude", "ok")
    side = bot.telegram.say("/btw which cat?")
    await bot.answers("ECHO which cat?")
    assert quoted(bot, "ECHO which cat?") == side


async def test_an_answer_overtaken_by_another_message_quotes_its_own(bot: Harness) -> None:
    await bot.start()
    telegram = bot.daemon.telegram
    first, second = bot.telegram.say("/status"), bot.telegram.say("/status")
    await bot.until(lambda: telegram._latest.get(0) == second)
    await telegram.send(0, "late answer", first)
    await telegram.send(0, "fresh answer", second)
    assert quoted(bot, "late answer") == first
    assert quoted(bot, "fresh answer") is None


async def test_an_album_answered_at_once_is_not_quoted(bot: Harness) -> None:
    await bot.start()
    for name in ("a", "b"):
        bot.telegram.say(caption=name, media_group_id="g", photo=[bot.telegram.file(b"pixels")])
    await bot.shows("ECHO")
    assert quoted(bot, "ECHO") is None


async def test_verbose_edits_one_message(bot: Harness) -> None:
    bot.mode("claude", "steer")
    await bot.start()
    bot.telegram.say("/verbose on")
    await bot.shows("Live view on")
    bot.telegram.say("hello")
    await bot.shows("▶ Bash ls projects")
    await bot.shows("ECHO hello")
    await bot.idle()
    assert any(text.startswith("✳️ Claude · ") and "✓ Bash ls projects" in text for text in bot.telegram.texts())


async def test_only_the_user_is_heard(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("intruder", sender=666, chat=666)
    bot.telegram.say("group", chat=-100)
    bot.telegram.say("/backend")
    await bot.shows("Agent: Claude")
    bot.telegram.press("Codex", sender=666)
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    assert len(bot.calls()) == 1 and bot.daemon.state.active_backend == "claude"
    assert all(params.get("chat_id", USER) == USER for _, params in bot.telegram.calls)


async def test_restart_during_a_turn_offers_a_retry(bot: Harness) -> None:
    bot.mode("claude", "slow")
    await bot.start()
    bot.telegram.say("hello")
    await bot.until(bot.calls)
    await bot.stop()
    bot.mode("claude", "ok")
    await bot.start()
    await bot.shows("subpilot restarted: the answer to “hello” is lost")
    bot.telegram.press("🔁 Retry")
    await bot.shows("ECHO hello")


async def test_memory_changes_open_the_next_message(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("WRITE USER.md Alex likes tea")  # its own edit is not sent back to it
    await bot.shows("WROTE USER.md")
    await bot.idle()
    bot.telegram.say("one")
    await bot.shows("ECHO one")
    await bot.idle()
    assert "tea" not in bot.calls()[-1]["prompt"]
    (bot.paths.workspace / "MEMORY.md").write_text("The server is called Nova")
    bot.telegram.say("two")
    await bot.shows("ECHO two")
    prompt = bot.calls()[-1]["prompt"]
    assert "The server is called Nova" in prompt and "tea" not in prompt
    assert "Alex likes tea" in (bot.paths.workspace / "AGENTS.md").read_text()


async def test_history_keeps_the_full_text(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    await bot.idle()
    exchange, = bot.daemon.history.conversation(bot.daemon.state.topic(0).current.id)
    assert (exchange.user, exchange.answer, exchange.backend) == ("hello", "ECHO hello", "claude")


async def test_init_is_suggested_once(bot: Harness) -> None:
    await bot.start()
    bot.daemon.state.init_suggested = False
    bot.telegram.say("hello")
    await bot.shows("/init asks you a few questions")
    assert bot.telegram.texts()[0].startswith("ECHO hello")
    bot.telegram.say("/init")
    await bot.until(lambda: len(bot.calls()) == 2)
    assert "Help the user set you up" in bot.calls()[1]["prompt"]
    await bot.idle()
    assert sum("/init asks" in text for text in bot.telegram.texts()) == 1
