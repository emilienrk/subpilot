"""A thin client for the few Telegram Bot API methods subpilot uses. It only ever writes to one private chat."""

import asyncio
import json
import logging
import mimetypes
from pathlib import Path
from typing import Any

import httpx

from . import markdown

logger = logging.getLogger(__name__)

API = "https://api.telegram.org"
POLL_S = 50
_PATIENT = 20  # attempts when Telegram is unreachable: an outage of a quarter of an hour must not lose an answer
_SERVER_ERROR_RETRIES = 3
_MAX_UPLOAD = 50 * 1024 * 1024
_MAX_PHOTO = 10 * 1024 * 1024
_SENDERS = {".jpg": "Photo", ".jpeg": "Photo", ".png": "Photo", ".webp": "Photo", ".gif": "Animation",
            ".mp4": "Video", ".mov": "Video", ".mp3": "Audio", ".m4a": "Audio", ".ogg": "Voice", ".oga": "Voice"}

Keyboard = list[list[tuple[str, str]]]  # rows of (label, callback data)


class TelegramError(Exception):
    """Telegram refused a request or could not be reached. The message never holds the token."""


class Refused(TelegramError):
    """Sending the same request again will not help."""


class Telegram:
    def __init__(self, token: str, chat_id: int, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token
        self._chat_id = chat_id
        self._latest: dict[int, int] = {}  # the user's last message in each topic
        self.always_quote: set[int] = set()  # messages answered beside other work
        # httpx logs whole URLs, and ours hold the token.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        self._http = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(60, connect=15))

    async def close(self) -> None:
        await self._http.aclose()

    # ── requests ──

    async def call(self, method: str, files: dict[str, Path] | None = None, http_timeout: float = 60,
                   attempts: int = _PATIENT, **params: Any) -> Any:
        """The `result` of a Bot API method. None parameters are left out."""
        data = {key: value if isinstance(value, str) else json.dumps(value)
                for key, value in params.items() if value is not None}
        for attempt in range(attempts):
            try:
                answer = await self._post(method, data, files, http_timeout)
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                if attempt == attempts - 1:
                    raise TelegramError(self._scrub(f"{method}: {error!r}")) from None
                await asyncio.sleep(min(60, 2 ** attempt))
                continue
            except httpx.HTTPError as error:
                raise TelegramError(self._scrub(f"{method}: {error!r}")) from None
            except ValueError as error:
                raise Refused(self._scrub(f"{method}: {error!r}")) from None
            if answer.get("ok"):
                return answer.get("result")
            wait = (answer.get("parameters") or {}).get("retry_after")
            code = answer.get("error_code", 0)
            if code != 429 and not 500 <= code < 600:
                raise Refused(self._scrub(f"{method}: {answer.get('description')}"))
            if code >= 500 and attempt < _SERVER_ERROR_RETRIES:
                wait = 2 ** attempt
            if wait is None or attempt == attempts - 1:
                raise TelegramError(self._scrub(f"{method}: {answer.get('description')}"))
            await asyncio.sleep(float(wait))
        raise AssertionError("unreachable")

    async def _post(self, method: str, data: dict[str, str], files: dict[str, Path] | None, http_timeout: float) -> Any:
        url = f"{API}/bot{self._token}/{method}"
        if not files:
            return self._response(await self._http.post(url, data=data, timeout=http_timeout))
        opened = {field: (path.name, path.open("rb"), mimetypes.guess_type(path.name)[0] or "application/octet-stream")
                  for field, path in files.items()}
        try:
            return self._response(await self._http.post(url, data=data, files=opened, timeout=600))
        finally:
            for _, file, _ in opened.values():
                file.close()

    def _response(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return {"ok": False, "error_code": response.status_code, "description": response.reason_phrase}

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "<token>")

    async def updates(self, offset: int) -> list[dict[str, Any]]:
        return list(await self.call("getUpdates", http_timeout=POLL_S + 15, attempts=1, offset=offset, timeout=POLL_S,
                                    allowed_updates=["message", "edited_message", "callback_query"]))

    # ── messages ──

    async def send(self, topic: int, text: str, reply_to: int | None = None,
                   keyboard: Keyboard | None = None, silent: bool = False) -> list[int]:
        """Send Markdown, in several messages when it is long; the keyboard goes under the last one."""
        ids = []
        pieces = markdown.split(text)
        for index, piece in enumerate(pieces):
            last = index == len(pieces) - 1
            message = await self._with_fallback(
                "sendMessage", piece, reply_markup=_markup(keyboard) if last and keyboard else None,
                **self._target(topic, reply_to if index == 0 else None, silent))
            ids.append(int(message["message_id"]))
        return ids

    async def send_rich(self, topic: int, text: str, reply_to: int | None = None, silent: bool = False) -> list[int]:
        """Send Markdown as one rich message. Raises Refused when it is over Telegram's limits, or not understood."""
        message = await self.call("sendRichMessage", rich_message={"html": markdown.to_rich_html(text)},
                                  **self._target(topic, reply_to, silent))
        return [int(message["message_id"])]

    async def delete(self, message_ids: list[int]) -> None:
        """Raises Refused for messages older than 48 hours."""
        for start in range(0, len(message_ids), 100):
            await self.call("deleteMessages", chat_id=self._chat_id, message_ids=message_ids[start:start + 100])

    async def rename_topic(self, topic: int, name: str) -> None:
        await self._quietly("editForumTopic", chat_id=self._chat_id, message_thread_id=topic, name=name)

    async def edit(self, message_id: int, text: str, keyboard: Keyboard | None = None) -> None:
        """Replace a message's text and buttons (no keyboard removes them)."""
        piece = markdown.split(text)[0]
        try:
            await self._with_fallback("editMessageText", piece, chat_id=self._chat_id, message_id=message_id,
                                      reply_markup=_markup(keyboard or []))
        except TelegramError as error:
            if "not modified" not in str(error):
                raise

    async def _with_fallback(self, method: str, text: str, **params: Any) -> Any:
        preview = {"is_disabled": True}
        try:
            return await self.call(method, text=markdown.to_html(text), parse_mode="HTML", link_preview_options=preview,
                                   **params)
        except TelegramError as error:
            if "thread not found" in str(error) and params.get("message_thread_id"):
                return await self._with_fallback(method, text, **{**params, "message_thread_id": None})
            if "parse entities" not in str(error) and "too long" not in str(error):
                raise
            return await self.call(method, text=text, link_preview_options=preview, **params)

    async def remove_keyboard(self, message_id: int) -> None:
        await self._quietly("editMessageReplyMarkup", chat_id=self._chat_id, message_id=message_id)

    async def send_file(self, topic: int, path: Path, voice: bool = False, silent: bool = False) -> list[int]:
        """Send a file in its natural form (photo, video, audio), or as a document when Telegram refuses that."""
        size = path.stat().st_size
        if size > _MAX_UPLOAD:
            raise Refused(f"{path.name} is over Telegram's limit of 50 MB")
        kind = "Voice" if voice else _SENDERS.get(path.suffix.lower(), "Document")
        if kind == "Photo" and size > _MAX_PHOTO:
            kind = "Document"
        target = self._target(topic, None, silent)
        try:
            message = await self.call(f"send{kind}", files={kind.lower(): path}, **target)
        except Refused:
            if kind == "Document":
                raise
            message = await self.call("sendDocument", files={"document": path}, **target)
        return [int(message["message_id"])]

    async def typing(self, topic: int) -> None:
        await self._quietly("sendChatAction", action="typing", chat_id=self._chat_id, message_thread_id=topic or None)

    async def answer_callback(self, callback_id: str) -> None:
        await self._quietly("answerCallbackQuery", callback_query_id=callback_id)

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        entries = [{"command": name, "description": text} for name, text in commands]
        await self._quietly("setMyCommands", commands=entries, scope={"type": "chat", "chat_id": self._chat_id})

    async def download(self, file_id: str, destination: Path) -> None:
        info = await self.call("getFile", file_id=file_id)
        url = f"{API}/file/bot{self._token}/{info['file_path']}"
        try:
            async with self._http.stream("GET", url, timeout=300) as response:
                response.raise_for_status()
                with destination.open("wb") as file:
                    async for chunk in response.aiter_bytes():
                        file.write(chunk)
        except httpx.HTTPError as error:
            raise TelegramError(self._scrub(f"download: {error!r}")) from None

    def heard(self, topic: int, message_id: int) -> None:
        """The user wrote this message: until the next one, answers to it need no quote."""
        self._latest[topic] = message_id

    def _target(self, topic: int, reply_to: int | None, silent: bool) -> dict[str, Any]:
        """Quote the message answered only when the user could not tell which one it is."""
        quote = reply_to and (reply_to in self.always_quote or self._latest.get(topic) != reply_to)
        reply = {"message_id": reply_to, "allow_sending_without_reply": True} if quote else None
        return {"chat_id": self._chat_id, "message_thread_id": topic or None, "reply_parameters": reply,
                "disable_notification": silent or None}

    async def _quietly(self, method: str, **params: Any) -> None:
        """For what is only comfort: a failure is logged and nothing more."""
        try:
            await self.call(method, attempts=1, **params)
        except TelegramError as error:
            logger.info("%s", error)


def _markup(keyboard: Keyboard) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": label, "callback_data": data} for label, data in row] for row in keyboard]}
