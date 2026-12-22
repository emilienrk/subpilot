"""The /verbose message: one message, edited while the agent works, with its actions and its text."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

from .delivery import duration
from .telegram import Telegram, TelegramError
from .turn import Turn

EVERY_S = 3.0
TYPING_EVERY_S = 4.5
_ACTIONS = 8
_TEXT = 600


@contextlib.asynccontextmanager
async def typing(telegram: Telegram, topic: int) -> AsyncIterator[None]:
    async def repeat() -> None:
        while True:
            await telegram.typing(topic)
            await asyncio.sleep(TYPING_EVERY_S)

    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        task.cancel()


@contextlib.asynccontextmanager
async def live_view(telegram: Telegram, turn: Turn, enabled: bool,
                    reply_to: int | None) -> AsyncIterator[list[int]]:
    """Yields the ids of the message it edits, if any."""
    if not enabled:
        yield []
        return
    message_id = (await telegram.send(turn.topic, _render(turn), reply_to))[0]

    async def refresh() -> None:
        shown = ""
        while True:
            await asyncio.sleep(EVERY_S)
            if (text := _render(turn)) != shown:
                with contextlib.suppress(TelegramError):
                    await telegram.edit(message_id, text)
                shown = text

    task = asyncio.create_task(refresh())
    try:
        yield [message_id]
    finally:
        task.cancel()
        with contextlib.suppress(TelegramError):
            await telegram.edit(message_id, _render(turn, over=True))


def _render(turn: Turn, over: bool = False) -> str:
    actions = turn.actions
    lines = [f"{turn.backend.mark} {turn.backend.label} · {duration(turn.seconds)} · {len(actions)} actions"]
    if len(actions) > _ACTIONS:
        lines.append(f"… {len(actions) - _ACTIONS} earlier")
    lines += [f"`{action.replace('`', chr(39))}`" for action in actions[-_ACTIONS:]]
    if not over:
        lines += [f"`▶ {current.replace('`', chr(39))}`" for current in turn.run.open_tools.values()]
        if turn.run.said:
            lines.append(f"💬 {turn.run.said[-_TEXT:]}")
    return "\n".join(lines)
