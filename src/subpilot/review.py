"""Review substantial conversations after a switch or idle period."""

import asyncio
import json
import logging
import time
from datetime import datetime

from . import prompts
from .buttons import Button, Card
from .config import Config
from .delivery import Delivery
from .engine import Engine
from .history import History
from .memory import Change, apply, contents, proposals, undo
from .paths import Paths
from .state import Conversation, State

logger = logging.getLogger(__name__)
QUIET_S = 45 * 60
CHECK_S = 60
INPUT_CHARS = 12_000
RETRY_S = 6 * 3600
MAX_FAILURES = 3


class MemoryReview:
    def __init__(self, config: Config, paths: Paths, state: State, history: History, engine: Engine,
                 delivery: Delivery) -> None:
        self._config = config
        self._workspace = paths.workspace
        self._state = state
        self._history = history
        self._engine = engine
        self._delivery = delivery
        self.wake = asyncio.Event()
        self._checked: dict[str, float] = {}

    async def loop(self) -> None:
        while True:
            self.wake.clear()
            await self.run()
            try:
                async with asyncio.timeout(CHECK_S):
                    await self.wake.wait()
            except TimeoutError:
                continue

    async def run(self) -> None:
        if not self._config.memory_review or self._engine.busy or self._state.incoming:
            return
        now = time.time()
        today = datetime.fromtimestamp(now, self._config.tz).date().isoformat()
        for topic in list(self._state.topics.values()):
            for conversation in (*topic.past, topic.current):
                if (not conversation.last_activity or conversation.reviewed_on == today
                        or now < conversation.review_after
                        or self._checked.get(conversation.id) == conversation.last_activity):
                    continue
                if conversation is topic.current and now - conversation.last_activity < QUIET_S:
                    continue
                if self._engine.busy:
                    return
                try:
                    await self._review(conversation, today)
                except Exception:
                    logger.exception("memory review failed for %s", conversation.id)

    async def _review(self, conversation: Conversation, today: str) -> None:
        activity = conversation.last_activity
        exchanges = await asyncio.to_thread(self._history.conversation, conversation.id)
        if self._engine.busy or self._state.incoming or conversation.last_activity != activity:
            return
        messages = {key: text for e in exchanges for key, text in e.typed.items()
                    if int(key) > conversation.reviewed_through}
        if len(messages) < 8 or sum(map(len, messages.values())) < 3000:
            self._checked[conversation.id] = activity
            return
        batch: dict[str, str] = {}
        remaining = INPUT_CHARS
        for key in sorted(messages, key=int):
            text = messages[key]
            if batch and len(text) > remaining:
                break
            batch[key] = text
            remaining -= len(text)
        memory = contents(self._workspace)
        prompt = prompts.REVIEW + json.dumps({"memory": memory, "messages": batch}, ensure_ascii=False)
        date = datetime.now(self._config.tz).strftime("%Y-%m-%d %H:%M %Z")
        changes: list[Change] = []
        try:
            answer = await self._engine.background(prompt, "review", "[memory review]")
            if not answer.turn.ok:
                raise RuntimeError(answer.turn.run.error)
            changes = apply(self._workspace, proposals(answer.turn.text), batch, date, memory)
        except Exception:
            logger.exception("memory review failed for %s", conversation.id)
            conversation.review_failures += 1
            conversation.review_after = time.time() + RETRY_S
            if conversation.review_failures < MAX_FAILURES:
                self._state.save()
                return  # otherwise give up on these messages
        conversation.review_failures = 0
        conversation.reviewed_through = max(map(int, batch))
        conversation.reviewed_on = today
        if changes:
            self._state.memory_changes = (changes + self._state.memory_changes)[:10]
            self._delivery.answer(0, "🧠 Memory updated. /memory shows what changed.")
        self._state.save()

    def card(self) -> Card:
        lines = [f"**{name}**\n{text}" for name, text in contents(self._workspace).items()]
        rows = []
        for number, change in enumerate(self._state.memory_changes, 1):
            lines.append(f"{number}. {change.date} · {change.file}\n"
                         f"{change.before or '(new)'} → {change.after or '(removed)'}\n{change.quotes}")
            rows.append([self._undo_button(number, change)])
        return Card("\n\n".join(lines), rows)

    def _undo_button(self, number: int, change: Change) -> Button:
        async def revert() -> Card:
            if change not in self._state.memory_changes or not undo(self._workspace, change):
                return Card("Cannot undo: this entry has changed since the review.")
            self._state.memory_changes.remove(change)
            self._state.save()
            return Card(f"Undone: {change.file} · {change.after or change.before}")

        return Button(f"Undo {number}", revert)
