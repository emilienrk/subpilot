"""/login: the CLIs' own login commands, relayed through the chat."""

import pytest

from .conftest import Harness


@pytest.mark.parametrize(("agent", "link"), [
    ("claude", "https://login.example/a?b_c=d_e"), ("agy", "https://login.example/agy")])
async def test_login_with_a_code_sent_to_the_bot(bot: Harness, agent: str, link: str) -> None:
    bot.mode(agent, "logged-out")
    await bot.start()
    bot.telegram.say("/login")
    await bot.shows("Which agent signs in?")
    bot.telegram.press(bot.daemon.engine.backends[agent].label)
    await bot.shows("Send me the code that it gives you")
    assert any(f'href="{link}"' in str(message.get("text")) for message in bot.telegram.messages.values())
    bot.telegram.say("good#code")
    await bot.shows("✅ signed in")
    assert bot.calls() == [] and bot.telegram.labels() == []  # the code never reached an agent


@pytest.mark.parametrize(("agent", "code"), [("codex", "6VSI-GCVPT"), ("opencode", "F421-CE83")])
async def test_login_with_a_code_to_enter_on_the_page(bot: Harness, agent: str, code: str) -> None:
    bot.mode(agent, "logged-out")
    await bot.start()
    bot.telegram.say(f"/login {agent}")
    if agent == "opencode":
        await bot.shows("Which account for opencode?")
        bot.telegram.press("GitHub Copilot")
    await bot.shows(f"Enter this code there: {code}")
    bot.telegram.say("hello")  # the chat goes on meanwhile
    await bot.shows("ECHO hello")
    (bot.fakes / "approved").touch()
    await bot.shows("✅ signed in")
    assert bot.telegram.labels() == []


async def test_login_offers_only_the_agents_that_are_not_signed_in(bot: Harness) -> None:
    bot.mode("codex", "logged-out")
    bot.mode("opencode", "old")
    await bot.start()
    bot.telegram.say("/login")
    shown = await bot.shows("Which agent signs in?")
    assert bot.telegram.labels() == ["Codex"] and "Already signed in: Claude (/login claude)" in shown
    bot.telegram.say("/login opencode")
    await bot.shows("version 1.18.35 is too old, subpilot needs version 2")
    bot.mode("codex", "ok")
    agy = bot.fakes / "agy"
    agy.write_text("#!/bin/sh\nexit 1\n")  # broken, without a word
    bot.telegram.say("/login")
    await bot.until(lambda: "Antigravity" in bot.telegram.labels())
    agy.unlink()
    bot.telegram.say("/login")
    await bot.shows("✅ Already signed in")


async def test_login_refused_then_cancelled(bot: Harness) -> None:
    bot.mode("claude", "logged-out")
    await bot.start()
    bot.telegram.say("/login claude")
    await bot.shows("Send me the code")
    bot.telegram.say("/login claude")
    await bot.shows("a login is already waiting for you")
    bot.telegram.say("wrong")
    assert "Paste code" not in await bot.shows("That code wasn't accepted")
    bot.telegram.say("/login claude")
    await bot.until(lambda: "Cancel" in bot.telegram.labels())
    bot.telegram.press("Cancel")
    await bot.shows("login cancelled")


async def test_login_code_precedes_open_agent_question(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say('TOOL ask_user {"question": "Which colour?"}')
    await bot.shows("Which colour?")
    bot.telegram.say("/login agy")
    await bot.shows("Send me the code")
    bot.telegram.say("good#code")
    await bot.shows("✅ signed in")
    bot.telegram.say("blue")
    await bot.answers("blue")
    await bot.idle()
    assert len(bot.calls()) == 1
    assert "good#code" not in bot.paths.history.read_text()
