"""The daemon's local socket: one JSON request per connection, one JSON answer."""

import asyncio
import json
import logging
import socket
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
_MAX_REQUEST = 16 * 1024 * 1024


def request(path: Path, message: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Blocking client, for the hook and the MCP server. Raises OSError or ValueError when there is no answer."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(str(path))
        client.sendall(json.dumps(message).encode() + b"\n")
        with client.makefile("rb") as answer:
            result = json.loads(answer.readline())
    if not isinstance(result, dict):
        raise ValueError("unexpected answer from the daemon")
    return result


async def serve(path: Path, handler: Handler) -> asyncio.Server:
    async def on_connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            answer = await _answer_unless_gone(reader, handler)
            if answer is not None:
                writer.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, ValueError) as error:
            logger.info("local request dropped: %r", error)
        finally:
            writer.close()

    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(on_connection, path, limit=_MAX_REQUEST)
    path.chmod(0o600)
    return server


async def _answer_unless_gone(reader: asyncio.StreamReader, handler: Handler) -> dict[str, Any] | None:
    """The handler's answer, or None when the client left first: its question is then withdrawn."""
    message = json.loads(await reader.readline())
    work = asyncio.ensure_future(handler(message))
    gone = asyncio.ensure_future(reader.read())
    try:
        await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            return None
        try:
            return work.result()
        except Exception as error:
            logger.exception("local request failed")
            return {"error": str(error)}
    finally:
        work.cancel()
        gone.cancel()
