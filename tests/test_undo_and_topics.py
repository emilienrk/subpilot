"""Correcting and undoing a message, topics that name themselves, and tasks that do not ring."""

import asyncio

import pytest

from .conftest import Harness

NEW_TOPIC = {"name": "New Chat", "icon_color": 1, "is_name_implicit": True}


async def exchange(bot: Harness, text: str, **more: object) -> int:
    message_id = bot.telegram.say(text, **more)  # type: ignore[arg-type]
    await bot.shows(f"ECHO {text}")
    await bot.idle()
    await bot.until(lambda: not bot.daemon.state.outbox)
    return message_id


async def test_undo_erases_the_last_exchange_everywhere(bot: Harness) -> None:
    await bot.start()
    await exchange(bot, "my cat is called Pixel")
    secret = await exchange(bot, "the code is 1234")
    command = bot.telegram.say("/undo")
    await bot.until(lambda: bot.telegram.sent("deleteMessages"))
    deleted = bot.telegram.sent("deleteMessages")[0]["message_ids"]
    assert secret in deleted and command in deleted and len(deleted) == 3
    assert not any("1234" in text for text in bot.telegram.texts())
    assert "1234" not in bot.paths.history.read_text() and "1234" not in bot.paths.state.read_text()
    await exchange(bot, "what do you know?")
    call = bot.calls()[-1]
    assert call["session"] is None and "Pixel" in call["prompt"] and "1234" not in call["prompt"]
    for left in (1, 0):
        bot.telegram.say("/undo")
        await bot.until(lambda left=left: len(bot.daemon.state.shown) == left)
    bot.telegram.say("/undo")
    await bot.shows("nothing to undo")
    assert bot.daemon.state.topic(0).current.title == ""


async def test_undo_stops_the_turn_and_spares_the_one_before(bot: Harness) -> None:
    await bot.start()
    await exchange(bot, "one")
    bot.mode("claude", "slow")
    running = bot.telegram.say("two")
    await bot.until(lambda: len(bot.calls()) == 2 and bot.daemon.engine.current)
    bot.telegram.say("/undo")
    await bot.until(lambda: bot.telegram.sent("deleteMessages"))
    assert running in bot.telegram.sent("deleteMessages")[0]["message_ids"]
    assert "ECHO one" in bot.telegram.texts() and "two" not in bot.paths.history.read_text()


async def test_undo_takes_a_failure_with_its_retry(bot: Harness) -> None:
    bot.mode("claude", "crash")
    await bot.start()
    bot.telegram.say("hello")
    await bot.shows("panic: something broke")
    bot.mode("claude", "ok")
    bot.telegram.press("🔁 Retry")
    await bot.shows("ECHO hello")
    await bot.idle()
    bot.telegram.say("/undo")
    await bot.until(lambda: bot.telegram.sent("deleteMessages"))
    assert not bot.daemon.state.shown


async def test_undo_of_old_messages_says_that_they_stay(bot: Harness) -> None:
    await bot.start()
    await exchange(bot, "hello")
    bot.telegram.refuse_delete = True
    bot.telegram.say("/undo")
    await bot.shows("Telegram keeps the messages")
    assert "hello" not in bot.paths.history.read_text()


async def test_undo_stays_in_its_topic(bot: Harness) -> None:
    await bot.start()
    await exchange(bot, "in one", topic=1)
    await exchange(bot, "in two", topic=2)
    bot.telegram.say("/undo", topic=1)
    await bot.until(lambda: bot.telegram.sent("deleteMessages"))
    assert bot.telegram.texts(1) == [] and bot.telegram.texts(2) == ["ECHO in two"]


async def test_correction_during_the_turn_reaches_the_agent(bot: Harness) -> None:
    bot.mode("claude", "steer")
    await bot.start()
    message_id = bot.telegram.say("book tuesday")
    await bot.until(lambda: bot.calls() and bot.daemon.engine.current)
    bot.telegram.correct(message_id, "book tuesday")  # Telegram also reports changes that are not the user's
    bot.telegram.correct(message_id, "book wednesday")
    answer = await bot.shows("ALSO")
    assert "corrected a message" in answer and "book wednesday" in answer and answer.count("ALSO") == 1


async def test_correction_of_a_waiting_message_replaces_it(bot: Harness) -> None:
    bot.mode("claude", "steer")
    await bot.start()
    bot.telegram.say("first", topic=1)
    await bot.until(bot.calls)
    message_id = bot.telegram.say("book tuesday", topic=2)
    bot.telegram.correct(message_id, "book wednesday")
    await bot.shows("ECHO book wednesday")
    await bot.idle()
    bot.telegram.correct(message_id, "too late")
    await exchange(bot, "next", topic=2)
    assert len(bot.calls()) == 3 and "tuesday" not in bot.calls()[1]["prompt"]


@pytest.mark.parametrize(("answer", "name"), [
    ("SAY It is up.\\n\\nTOPIC: Server status", "Server status"), ("SAY It is up.", "SAY It is up.")])
async def test_a_topic_without_a_name_gets_one(bot: Harness, answer: str, name: str) -> None:
    await bot.start()
    bot.telegram.say(topic=5, forum_topic_created=NEW_TOPIC)
    bot.telegram.say(answer, topic=5)
    await bot.until(lambda: bot.telegram.sent("editForumTopic"))
    renamed, = bot.telegram.sent("editForumTopic")
    assert (renamed["message_thread_id"], renamed["name"]) == (5, name)
    await bot.shows("It is up.")
    assert bot.telegram.texts() == ["It is up."]
    recorded, = bot.daemon.history.conversation(bot.daemon.state.topic(5).current.id)
    assert recorded.answer == "It is up."
    await exchange(bot, "again", topic=5)
    assert "no name yet" not in bot.calls()[-1]["prompt"] and len(bot.telegram.sent("editForumTopic")) == 1


async def test_a_topic_named_by_the_user_keeps_its_name(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say(topic=5, forum_topic_created={"name": "Work", "icon_color": 1})
    bot.telegram.say(topic=6, forum_topic_created=NEW_TOPIC)
    bot.telegram.say(topic=6, forum_topic_edited={"name": "Home"})
    for topic in (5, 6):
        await exchange(bot, f"hello {topic}", topic=topic)
    assert not bot.telegram.sent("editForumTopic") and len(bot.telegram.texts()) == 2


@pytest.mark.parametrize(("schedule", "work", "ring", "silent"), [
    ("0 8 * * *", {"prompt": "SAY done"}, None, True), ("0 8 * * *", {"prompt": "SAY done"}, True, False),
    ("2099-01-01 08:00", {"prompt": "SAY done"}, None, False), ("0 8 * * *", {"command": "echo done"}, None, False),
    ("0 8 * * *", {"command": "echo done"}, False, True), ("0 8 * * *", {"command": "echo done >&2; exit 1"}, False, False)])
async def test_only_what_matters_rings(bot: Harness, schedule: str, work: dict[str, str], ring: bool | None,
                                       silent: bool) -> None:
    await bot.start()
    scheduler = bot.daemon.scheduler
    scheduler.start(scheduler.add("Job", schedule, ring=ring, **work))  # type: ignore[arg-type]
    await bot.shows("done")
    assert bool(bot.telegram.sent("sendMessage")[-1].get("disable_notification")) is silent


async def test_mute_button(bot: Harness) -> None:
    await bot.start()
    task = bot.daemon.scheduler.add("Job", "0 8 * * *", "SAY done")
    bot.telegram.say("/tasks")
    await bot.until(bot.telegram.labels)
    bot.telegram.press("⏰ Job")
    await bot.until(lambda: "Unmute" in bot.telegram.labels())
    bot.telegram.press("Unmute")
    await bot.until(lambda: task.rings)
    await asyncio.sleep(0)
    await bot.until(lambda: "Mute" in bot.telegram.labels())
