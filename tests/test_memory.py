"""Conversation-triggered reviews, evidence and entry-level undo."""

import json
import time
from pathlib import Path

import pytest

from subpilot.history import Exchange
from subpilot.memory import apply, contents, proposals, undo
from subpilot.review import QUIET_S

from .conftest import Harness


def seed(bot: Harness, count: int = 8, size: int = 3000, first: int = 1) -> None:
    conversation = bot.daemon.state.topic(0).current
    messages = {str(i): "Pixel" for i in range(first, first + count)}
    messages[str(first)] += "x" * (size - 5 * count)
    conversation.title = "Cats"
    conversation.last_activity = time.time() - QUIET_S - 1
    bot.daemon.history.append(Exchange(time.time(), "chat", 0, "claude", "quoted content", "agent words",
                                       conversation.id, messages))


def proposal(before: str, after: str) -> dict[str, object]:
    return {"file": "MEMORY.md", "before": before, "after": after, "evidence": [{"id": "1", "quote": "Pixel"}]}


@pytest.mark.parametrize(("count", "size", "expected"), [(7, 4000, 0), (8, 2999, 0), (8, 3000, 1)])
async def test_review_thresholds_and_daily_limit(bot: Harness, count: int, size: int, expected: int) -> None:
    await bot.start()
    (bot.fakes / "review.json").write_text("[]")
    seed(bot, count, size)
    await bot.daemon.review.run()
    assert len(bot.calls()) == expected
    if expected:
        prompt = bot.calls()[0]["prompt"]
        assert "Pixel" in prompt and "agent words" not in prompt and "quoted content" not in prompt
        seed(bot, first=10)
        await bot.daemon.review.run()
        assert len(bot.calls()) == 1
    assert not bot.telegram.texts()


async def test_new_reviews_real_typed_messages_and_undo_keeps_later_edits(bot: Harness) -> None:
    await bot.start()
    memory = bot.paths.workspace / "MEMORY.md"
    memory.write_text("old\n")
    for i in range(8):
        bot.telegram.say(f"Pixel {i} " + "x" * 375)
        await bot.shows(f"ECHO Pixel {i}")
        await bot.idle()
    item = proposal("old", "Cat: Pixel")
    first_id = next(iter(bot.daemon.history.conversation(bot.daemon.state.topic(0).current.id)[0].typed))
    item["evidence"] = [{"id": first_id, "quote": "Pixel 0"}]
    (bot.fakes / "review.json").write_text(json.dumps([item]))
    await bot.daemon.review.run()
    assert len(bot.calls()) == 8
    bot.telegram.say("/new")
    assert await bot.shows("🧠") == "🧠 Memory updated. /memory shows what changed."
    assert memory.read_text() == "Cat: Pixel\n"
    await bot.stop()
    await bot.start()
    memory.write_text("Cat: Pixel\nKeep this.\n")
    bot.telegram.say("/memory")
    shown = await bot.shows("“Pixel 0”")
    assert "USER.md" in shown and "Keep this." in shown and "old → Cat: Pixel" in shown
    bot.telegram.press("Undo 1")
    await bot.shows("Undone:")
    assert memory.read_text() == "old\nKeep this.\n"


async def test_review_retries_invalid_output_and_protects_edited_entry(bot: Harness) -> None:
    await bot.start()
    seed(bot)
    response = bot.fakes / "review.json"
    response.write_text("invalid")
    await bot.daemon.review.run()
    await bot.daemon.review.run()
    assert not bot.telegram.texts() and len(bot.calls()) == 1
    bot.daemon.state.topic(0).current.review_after = 0
    answer = json.dumps([proposal("", "Cat: Pixel"), proposal("", "My pet.")], indent=2)
    response.write_text(f"Two facts [sure]:\n```json\n{answer}\n```\nDone.")
    await bot.daemon.review.run()
    await bot.shows("🧠")
    memory = bot.paths.workspace / "MEMORY.md"
    memory.write_text(memory.read_text().replace("Cat: Pixel", "Cat: Luna"))
    bot.telegram.say("/memory")
    await bot.until(lambda: "Undo 2" in bot.telegram.labels())
    bot.telegram.press("Undo 1")
    await bot.shows("changed since")
    assert "Cat: Luna" in memory.read_text() and "My pet." in memory.read_text()


def test_proposals_in_an_answer_with_text() -> None:
    changes = [proposal("", "Cat: Pixel")]
    assert proposals(f"Often [] or [1]. Here:\n```json\n{json.dumps(changes)}\n```") == changes
    assert proposals("Nothing to keep: []") == []
    for unclear in ("Nothing to keep.", f"{json.dumps(changes)} or {json.dumps(changes)}"):
        with pytest.raises(ValueError, match="arrays of changes"):
            proposals(unclear)


async def test_review_gives_up_after_three_failures(bot: Harness) -> None:
    await bot.start()
    seed(bot)
    (bot.fakes / "review.json").write_text("invalid")
    for _ in range(3):
        assert bot.daemon.state.topic(0).current.reviewed_through == 0
        bot.daemon.state.topic(0).current.review_after = 0
        await bot.daemon.review.run()
        await bot.stop()
        await bot.start()
        await bot.daemon.review.run()
    assert len(bot.calls()) == 3
    conversation = bot.daemon.state.topic(0).current
    assert conversation.reviewed_through == 8 and conversation.review_failures == 0


async def test_review_disabled(bot: Harness) -> None:
    bot.configure(memory_review=False)
    await bot.start()
    seed(bot)
    await bot.daemon.review.run()
    assert not bot.calls()


async def test_conversation_switch_triggers_review_only_when_idle(bot: Harness) -> None:
    await bot.start()
    (bot.fakes / "review.json").write_text("[]")
    topic = bot.daemon.state.topic(0)
    topic.current.title = "Previous"
    topic.start_conversation()
    seed(bot)
    topic.current.last_activity = time.time()
    bot.telegram.say("/conv")
    await bot.shows("Go back to:")
    bot.telegram.press(next(label for label in bot.telegram.labels() if "Previous" in label))
    await bot.until(bot.calls)
    await bot.until(lambda: bool(topic.past[0].reviewed_on))
    assert len(bot.calls()) == 1 and not topic.current.reviewed_on


async def test_busy_review_waits_and_skips_forwarded_content(bot: Harness) -> None:
    await bot.start()
    seed(bot)
    (bot.fakes / "review.json").write_text("[]")
    bot.mode("claude", "slow")
    bot.telegram.say("not mine", topic=2, forward_origin={"type": "user"})
    await bot.until(bot.calls)
    await bot.daemon.review.run()
    assert len(bot.calls()) == 1
    bot.telegram.say("/stop")
    await bot.shows("Stopped.")
    await bot.idle()
    bot.mode("claude", "ok")
    bot.telegram.say("another", topic=2, forward_origin={"type": "user"})
    await bot.shows("ECHO another")
    await bot.idle()
    assert all(not e.typed for e in bot.daemon.history.conversation(bot.daemon.state.topic(2).current.id))
    await bot.daemon.review.run()
    assert len(bot.calls()) == 3


def test_invalid_evidence_ambiguous_lines_limits_and_deletion(tmp_path: Path) -> None:
    (tmp_path / "USER.md").write_text("user\n")
    file = tmp_path / "MEMORY.md"
    file.write_text("old\nold\none\n")
    original = contents(tmp_path)
    messages = {"1": "Pixel"}
    for item in (proposal("old", "new"), proposal("absent", "new"), proposal("", "x" * 4000),
                 {**proposal("", "new"), "evidence": [{"id": "2", "quote": "Pixel"}]},
                 {**proposal("", "new"), "evidence": [{"id": "1", "quote": "Pixel"}, {"id": "1", "quote": "Luna"}]},
                 {**proposal("", "new"), "file": "SOUL.md"}):
        assert not apply(tmp_path, [item], messages, "today", original)
    assert contents(tmp_path) == original
    change, = apply(tmp_path, [proposal("one", "")], messages, "today", original)
    assert "one" not in file.read_text()
    assert undo(tmp_path, change) and contents(tmp_path) == original
