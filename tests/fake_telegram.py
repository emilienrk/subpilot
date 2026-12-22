"""A Bot API server in memory, plugged into the client as an httpx transport."""

import asyncio
import json
import re
from email.parser import BytesParser
from typing import Any
from urllib.parse import parse_qsl

import httpx

USER = 4242
TOKEN = "123456:TEST-token"


class FakeTelegram(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.messages: dict[int, dict[str, Any]] = {}  # what the chat shows, by message id
        self.files: dict[str, bytes] = {}
        self.refuse_html = False
        self.refuse_rich = False
        self.refuse_delete = False
        self.server_errors = 0  # how many messages to fail
        self._updates: list[dict[str, Any]] = []
        self._next_id = 100
        self._changed = asyncio.Event()

    # ── the user's side ──

    def push(self, kind: str, body: dict[str, Any]) -> None:
        self._next_id += 1
        self._updates.append({"update_id": self._next_id, kind: body})
        self._changed.set()

    def say(self, text: str = "", topic: int = 0, sender: int = USER, chat: int = USER, **more: Any) -> int:
        self._next_id += 1
        message = {"message_id": self._next_id, "from": {"id": sender}, "chat": {"id": chat, "type": "private"}, **more}
        if text:
            message["text"] = text
        if topic:
            message |= {"message_thread_id": topic, "is_topic_message": True}
        self.push("message", message)
        return int(message["message_id"])

    def correct(self, message_id: int, text: str) -> None:
        self.push("edited_message", {"message_id": message_id, "from": {"id": USER}, "text": text,
                                     "chat": {"id": USER, "type": "private"}})

    def file(self, content: bytes, name: str | None = None) -> dict[str, Any]:
        identifier = f"f{len(self.files)}"
        self.files[identifier] = content
        return {"file_id": identifier, "file_unique_id": identifier, **({"file_name": name} if name else {})}

    def press(self, label: str, sender: int = USER) -> None:
        """Press the newest button with this label."""
        for message_id in sorted(self.messages, reverse=True):
            for button in self.buttons(message_id):
                if button["text"] == label:
                    self.push("callback_query", {
                        "id": "c", "from": {"id": sender}, "data": button["callback_data"],
                        "message": {"message_id": message_id, "chat": {"id": USER, "type": "private"}}})
                    return
        raise AssertionError(f"no button {label!r} in {self.labels()}")

    # ── what the chat shows ──

    def buttons(self, message_id: int) -> list[dict[str, str]]:
        markup = self.messages[message_id].get("reply_markup") or {}
        return [button for row in markup.get("inline_keyboard", []) for button in row]

    def labels(self) -> list[str]:
        return [button["text"] for message_id in self.messages for button in self.buttons(message_id)]

    def texts(self, topic: int | None = None) -> list[str]:
        return [re.sub(r"<[^>]+>", "", message["text"]) for message in list(self.messages.values())
                if "text" in message and topic in (None, int(message.get("message_thread_id", 0)))]

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == method]

    # ── the server's side ──

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path, prefix = request.url.path, f"/bot{TOKEN}/"
        if path.startswith(f"/file{prefix}"):
            return httpx.Response(200, content=self.files[path.rsplit("/", 1)[1]], request=request)
        method, params = path.removeprefix(prefix), _parameters(request, await request.aread())
        if method == "getUpdates":
            return self._reply(request, await self._poll(params["offset"]))
        self.calls.append((method, params))
        if self.server_errors and method == "sendMessage":
            self.server_errors -= 1
            return httpx.Response(502, json={"ok": False, "error_code": 502, "description": "Bad Gateway"})
        if self.refuse_html and params.get("parse_mode") == "HTML":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: can't parse entities"})
        if (self.refuse_rich and method == "sendRichMessage") or (self.refuse_delete and method == "deleteMessages"):
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: refused"})
        return self._reply(request, self._act(method, params))

    def _reply(self, request: httpx.Request, result: Any) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": result}, request=request)

    async def _poll(self, offset: int) -> list[dict[str, Any]]:
        self._updates = [update for update in self._updates if update["update_id"] >= offset]
        if not self._updates:
            self._changed.clear()
            try:
                async with asyncio.timeout(0.5):
                    await self._changed.wait()
            except TimeoutError:
                return []
        return list(self._updates)

    def _act(self, method: str, params: dict[str, Any]) -> Any:
        if method == "getFile":
            return {"file_path": f"files/{params['file_id']}"}
        if method.startswith("send") and method != "sendChatAction":
            self._next_id += 1
            self.messages[self._next_id] = params
            if method == "sendRichMessage":
                params["text"] = params["rich_message"]["html"].replace("<br>", "\n")
            return {"message_id": self._next_id}
        if method == "editMessageText":
            self.messages[params["message_id"]] |= {"text": params["text"], "reply_markup": params["reply_markup"]}
        if method == "editMessageReplyMarkup" and params["message_id"] in self.messages:
            self.messages[params["message_id"]]["reply_markup"] = None
        if method == "deleteMessages":
            for message_id in params["message_ids"]:
                self.messages.pop(message_id, None)
        return True


def _parameters(request: httpx.Request, body: bytes) -> dict[str, Any]:
    kind = request.headers.get("content-type", "")
    if not kind.startswith("multipart/"):
        return {key: _value(value) for key, value in parse_qsl(body.decode(), keep_blank_values=True)}
    parts = BytesParser().parsebytes(f"Content-Type: {kind}\r\n\r\n".encode() + body)
    params: dict[str, Any] = {}
    for part in parts.get_payload():
        name = part.get_param("name", header="content-disposition")
        content = part.get_payload(decode=True)
        params[name] = (part.get_filename(), content) if part.get_filename() else _value(content.decode())
    return params


def _value(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text
