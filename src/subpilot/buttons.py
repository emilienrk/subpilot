"""Inline buttons that never stay around: one press, or 10 minutes, and they are gone."""

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .state import State
from .telegram import Keyboard, Telegram, TelegramError

logger = logging.getLogger(__name__)

LIFETIME_S = 600.0


@dataclass
class Card:
    """A message with buttons."""
    text: str
    rows: list[list["Button"]] = field(default_factory=list)


# What a press does. It may return the card that replaces the message.
Action = Callable[[], Awaitable[Card | None]]


@dataclass
class Button:
    label: str
    action: Action


@dataclass
class _Open:
    message_id: int
    card: Card
    on_expire: Callable[[], None] | None
    expired_note: str
    timer: asyncio.Task[None] | None = None


class Buttons:
    def __init__(self, telegram: Telegram, state: State) -> None:
        self._telegram = telegram
        self._state = state
        self._open: dict[str, _Open] = {}

    async def remove_stale(self) -> None:
        """After a restart, the buttons of the previous process lead nowhere."""
        stale, self._state.keyboards = self._state.keyboards, []
        self._state.save()
        for message_id in stale:
            await self._telegram.remove_keyboard(message_id)

    async def send(self, topic: int, card: Card, reply_to: int | None = None,
                   on_expire: Callable[[], None] | None = None, expired_note: str = "") -> str:
        """Send a card; the returned key closes it."""
        key = secrets.token_hex(4)
        ids = await self._telegram.send(topic, card.text, reply_to, _keyboard(key, card))
        self._register(key, _Open(ids[-1], card, on_expire, expired_note))
        return key

    async def press(self, data: str) -> None:
        key, _, position = data.partition(":")
        opened = self._forget(key)
        if opened is None:
            return
        button = [button for row in opened.card.rows for button in row][int(position)]
        try:
            replacement = await button.action()
        except Exception as error:
            logger.exception("button %r failed", button.label)
            replacement = Card(f"❌ {error}")
        if replacement is None:
            await self._telegram.remove_keyboard(opened.message_id)
            return
        key = secrets.token_hex(4)
        with contextlib.suppress(TelegramError):
            await self._telegram.edit(opened.message_id, replacement.text, _keyboard(key, replacement))
            if replacement.rows:
                self._register(key, _Open(opened.message_id, replacement, opened.on_expire, opened.expired_note))

    async def close(self, key: str, note: str = "") -> None:
        """Remove a card's buttons, and add a note under its text."""
        opened = self._forget(key)
        if opened is None:
            return
        if note:
            with contextlib.suppress(TelegramError):
                await self._telegram.edit(opened.message_id, f"{opened.card.text}\n\n{note}")
        else:
            await self._telegram.remove_keyboard(opened.message_id)

    def _register(self, key: str, opened: _Open) -> None:
        self._open[key] = opened
        opened.timer = asyncio.create_task(self._expire(key, opened))
        self._state.keyboards.append(opened.message_id)
        self._state.save()

    def _forget(self, key: str) -> _Open | None:
        opened = self._open.pop(key, None)
        if opened is not None:
            if opened.timer is not None and opened.timer is not asyncio.current_task():
                opened.timer.cancel()
            self._state.keyboards.remove(opened.message_id)
            self._state.save()
        return opened

    async def _expire(self, key: str, opened: _Open) -> None:
        await asyncio.sleep(LIFETIME_S)
        await self.close(key, opened.expired_note)
        if opened.on_expire is not None:
            opened.on_expire()


def _keyboard(key: str, card: Card) -> Keyboard:
    positions = iter(range(sum(len(row) for row in card.rows)))
    return [[(button.label, f"{key}:{next(positions)}") for button in row] for row in card.rows]
