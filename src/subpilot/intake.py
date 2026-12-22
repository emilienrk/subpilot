"""Telegram updates in: the allowlist, albums grouped into one message, and files downloaded to inbox/."""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

from .state import Message, State
from .telegram import Telegram, TelegramError

logger = logging.getLogger(__name__)

ALBUM_WAIT_S = 1.5  # the messages of an album arrive one by one
_QUOTE_CHARS = 1500
_FILES = ("document", "video", "animation", "audio", "video_note", "sticker")


class Intake:
    def __init__(self, telegram: Telegram, user_id: int, inbox: Path, on_message: Callable[[Message], Awaitable[None]],
                 on_press: Callable[[str], Awaitable[None]], on_edit: Callable[[int, str], Awaitable[None]],
                 state: State) -> None:
        self._state = state
        self._telegram = telegram
        self._user_id = user_id
        self._inbox = inbox
        self._on_message = on_message
        self._on_press = on_press
        self._on_edit = on_edit
        self._albums: dict[str, list[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._in_order = asyncio.Lock()

    def accept(self, update: dict[str, Any]) -> dict[str, Any] | None:
        """Only private messages from the owner enter durable storage."""
        if press := update.get("callback_query"):
            if self._allowed(press.get("from"), (press.get("message") or {}).get("chat")):
                self._spawn(self._press(press))
            return None
        raw = update.get("message")
        if not isinstance(raw, dict) or not self._allowed(raw.get("from"), raw.get("chat")):
            return None
        self._notice_topic(raw)
        return None if any(key.startswith("forum_topic_") for key in raw) else raw

    def _notice_topic(self, raw: dict[str, Any]) -> None:
        """A topic whose name Telegram chose gets one from its first answer, unless the user names it before."""
        number = int(raw.get("message_thread_id") or 0)
        created = raw.get("forum_topic_created") or (raw.get("reply_to_message") or {}).get("forum_topic_created") or {}
        if created.get("is_name_implicit") and number and number not in self._state.topics:
            self._state.topic(number).unnamed = True
        if (raw.get("forum_topic_edited") or {}).get("name") and number in self._state.topics:
            self._state.topic(number).unnamed = False

    def edited(self, raw: dict[str, Any]) -> None:
        """Call it after receive() for the messages that came before."""
        text = raw.get("text") or raw.get("caption") or ""
        if text and not text.startswith("/") and self._allowed(raw.get("from"), raw.get("chat")):
            self._spawn(self._edited(raw["message_id"], text))

    async def _edited(self, message_id: int, text: str) -> None:
        async with self._in_order:
            await self._on_edit(message_id, text)

    def drop_repeated(self) -> Iterator[tuple[int, str]]:
        """Forget the messages and albums interrupted twice: yields the topic and the text of each.

        One at a time: the caller saves its warning together with the removal."""
        groups: dict[Any, list[dict[str, Any]]] = {}
        for raw in self._state.incoming:
            groups.setdefault(raw.get("media_group_id") or raw["message_id"], []).append(raw)
        for parts in groups.values():
            if all(part.get("_replayed") for part in parts):  # an album that grew since is whole only now
                self._state.incoming = [raw for raw in self._state.incoming if raw not in parts]
                texts = [part.get("text") or part.get("caption") or "" for part in parts]
                yield _topic(parts[0]), " ".join(texts).strip()

    def recover(self) -> None:
        # Mark the replay before dispatch so a crashing update cannot cause a restart loop.
        for raw in self._state.incoming:
            raw["_replayed"] = True
        self._state.save()
        for raw in self._state.incoming:
            self.receive(raw)

    def receive(self, raw: dict[str, Any]) -> None:
        album = raw.get("media_group_id")
        if album is None:
            self._spawn(self._receive([raw]))
        elif album in self._albums:
            self._albums[album].append(raw)
            return  # answers go to the first message of an album
        else:
            self._albums[album] = [raw]
            self._spawn(self._receive_album(album))
        self._telegram.heard(_topic(raw), raw["message_id"])

    def _allowed(self, sender: dict[str, Any] | None, chat: dict[str, Any] | None) -> bool:
        return (sender is not None and chat is not None and sender.get("id") == self._user_id
                and chat.get("id") == self._user_id and chat.get("type") == "private")

    def _spawn(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _press(self, press: dict[str, Any]) -> None:
        await self._telegram.answer_callback(press["id"])
        await self._on_press(str(press.get("data") or ""))

    async def _receive_album(self, album: str) -> None:
        await asyncio.sleep(ALBUM_WAIT_S)
        await self._receive(self._albums.pop(album))

    async def _receive(self, parts: list[dict[str, Any]]) -> None:
        topic = _topic(parts[0])
        try:
            # /stop must not wait behind a long download.
            if str(parts[0].get("text") or "").startswith("/stop"):
                await self._on_message(await self._convert(parts))
            else:
                async with self._in_order:
                    message = await self._convert(parts)
                    if message.text or message.files or message.voices:
                        await self._on_message(message)
                    else:
                        await self._telegram.send(topic, "⚠️ I cannot read this kind of message.", message.message_id)
        except Exception as error:
            logger.exception("message not handled")
            await self._telegram.send(topic, f"❌ {error}", parts[0].get("message_id"))
        self._state.received(parts[0]["message_id"])
        self._state.save()

    async def _convert(self, parts: list[dict[str, Any]]) -> Message:
        first = parts[0]
        texts = [part.get("text") or part.get("caption") or _other_content(part) for part in parts]
        message = Message(_topic(first), first.get("message_id"), "\n".join(text for text in texts if text),
                          quoted=_quoted(first), album=[part["message_id"] for part in parts[1:]])
        message.typed = (not message.text.startswith("/") and not any(p.get("forward_origin") for p in parts)
                         and any(p.get("text") or p.get("caption") for p in parts))
        for part in parts:
            await self._save_media(part, message.files, message.voices)
        if original := first.get("reply_to_message"):
            with contextlib.suppress(TelegramError):  # too big, maybe: the message itself still counts
                await self._save_media(original, message.files, message.files)
        return message

    async def _save_media(self, part: dict[str, Any], files: list[str], voices: list[str]) -> None:
        if photo := part.get("photo"):
            files.append(await self._download(photo[-1], ".jpg"))
        elif voice := part.get("voice"):
            voices.append(await self._download(voice, ".ogg"))
        elif kind := next((kind for kind in _FILES if part.get(kind)), None):
            files.append(await self._download(part[kind], ".mp4" if kind == "video_note" else ""))

    async def _download(self, file: dict[str, Any], suffix: str) -> str:
        """Save a file under a safe, unique name. Raises TelegramError (bots cannot read files over 20 MB)."""
        name = re.sub(r"[^\w.-]+", "_", Path(str(file.get("file_name") or "file" + suffix)).name)[-80:]
        self._inbox.mkdir(parents=True, exist_ok=True)
        destination = self._inbox / f"{time.strftime('%Y%m%d-%H%M%S')}-{file.get('file_unique_id', '')}-{name}"
        try:
            await self._telegram.download(file["file_id"], destination)
        except TelegramError as error:
            raise TelegramError(f"file not received: {error}") from None
        return str(destination)


def _topic(raw: dict[str, Any]) -> int:
    return int(raw.get("message_thread_id") or 0) if raw.get("is_topic_message") else 0


def _quoted(raw: dict[str, Any]) -> str:
    original = raw.get("reply_to_message") or {}
    text = (raw.get("quote") or {}).get("text") or original.get("text") or original.get("caption") or _rich_text(
        original.get("rich_message") or {})
    return text if len(text) <= _QUOTE_CHARS else text[:_QUOTE_CHARS] + "…"


def _rich_text(node: Any) -> str:
    """The text of a rich message, of one of its blocks, or of a formatted text."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(map(_rich_text, node))
    table = "\n".join(" | ".join(map(_rich_text, row)) for row in node.get("cells", ()))
    nested = "\n".join(map(_rich_text, (*node.get("items", ()), *node.get("blocks", ()))))
    return "\n".join(part for part in (_rich_text(node.get("summary", "")), _rich_text(node.get("text", "")), table,
                                       nested) if part)


def _other_content(raw: dict[str, Any]) -> str:
    if rich := raw.get("rich_message"):
        return _rich_text(rich)
    if location := raw.get("location"):
        return f"Location: {location.get('latitude')}, {location.get('longitude')}"
    if contact := raw.get("contact"):
        return f"Contact: {contact.get('first_name', '')} {contact.get('last_name', '')} {contact.get('phone_number')}"
    return ""
