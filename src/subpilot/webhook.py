"""Optional HTTP endpoint on localhost: POST /webhook/<name> wakes an agent with the event."""

import asyncio
import hmac
import logging
import re
from collections.abc import Awaitable, Callable

from . import prompts
from .config import Config, WebhookRoute
from .delivery import SILENT, Delivery
from .engine import AgentUnavailable, Engine

logger = logging.getLogger(__name__)

SECRET_HEADER = "x-subpilot-secret"
_MAX_BODY = 1024 * 1024
_MAX_WAITING = 20
_READ_TIMEOUT_S = 15
_REASONS = {202: "Accepted", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
            413: "Content Too Large", 429: "Too Many Requests"}


class WebhookServer:
    def __init__(self, config: Config, on_event: Callable[[str, str], Awaitable[None]]) -> None:
        self._secret = config.webhook_secret.encode()
        self._port = config.webhook.port
        self._on_event = on_event
        self._events: set[asyncio.Task[None]] = set()

    async def start(self) -> asyncio.Server:
        return await asyncio.start_server(self._on_connection, "127.0.0.1", self._port)

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(_READ_TIMEOUT_S):
                status = await self._handle(reader)
        except (TimeoutError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            status = 400
        writer.write(f"HTTP/1.1 {status} {_REASONS[status]}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        try:
            await writer.drain()
        except ConnectionError:
            logger.info("webhook client left before the answer")
        finally:
            writer.close()

    async def _handle(self, reader: asyncio.StreamReader) -> int:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
        method, path, _ = head[0].split(" ", 2)
        headers = {name.strip().lower(): value.strip() for name, _, value in (line.partition(":") for line in head[1:])}
        if not hmac.compare_digest(headers.get(SECRET_HEADER, "").encode("latin-1"), self._secret):
            return 401
        route = re.fullmatch(r"/webhook/([A-Za-z0-9_-]{1,64})", path)
        if route is None:
            return 404
        if method != "POST":
            return 405
        length = int(headers.get("content-length", ""))
        if not 0 <= length <= _MAX_BODY:
            return 413
        body = (await reader.readexactly(length)).decode(errors="replace")
        if len(self._events) >= _MAX_WAITING:
            return 429
        event = asyncio.create_task(self._run(route[1], body))
        self._events.add(event)
        event.add_done_callback(self._events.discard)
        return 202

    async def _run(self, name: str, body: str) -> None:
        try:
            await self._on_event(name, body)
        except Exception:
            logger.exception("webhook %s failed", name)


async def answer_event(engine: Engine, delivery: Delivery, config: Config, name: str, payload: str) -> None:
    """Have an agent handle the event in a fresh conversation, and send its answer."""
    route = config.webhook.routes.get(name, WebhookRoute())
    prompt = prompts.WEBHOOK.format(name=name, prompt=route.prompt or prompts.WEBHOOK_DEFAULT, payload=payload)
    try:
        answer = await engine.background(prompt, "webhook", f"[webhook {name}] {payload}", route.backend)
    except AgentUnavailable as error:
        delivery.answer(0, f"❌ Webhook {name}: {error}")
        return
    turn = answer.turn
    if turn.ok and turn.text.strip() == SILENT:
        return
    problem = "🛑 Stopped." if turn.stopped else engine.failure_text(turn)
    text = turn.text if turn.ok else f"Webhook {name}\n{problem}"
    delivery.answer(0, f"{answer.notice}\n\n{text}".strip())
