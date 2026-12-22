"""The `subpilot` MCP server that every agent starts: python -m subpilot.mcp_server <agent> <home>.

A thin proxy from stdio JSON-RPC to the daemon's socket. It holds no secret and no state."""

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

from .ipc import request
from .paths import Paths

_TIMEOUT_S = 650
_PROTOCOL = "2025-06-18"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "task",
        "description": "Scheduled tasks. With a prompt, each run wakes an agent in a new conversation, and its answer "
                       "is sent to the user on Telegram: the prompt must stand on its own. With a command, each run is "
                       "a shell command without any agent or quota: what it prints is sent as it is, nothing when it "
                       "prints nothing, and its stderr when it fails. The output is shown as Markdown: put aligned "
                       "columns and raw text between ``` lines. Prefer a command when no judgment is needed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list", "run", "update", "pause", "resume",
                                                       "delete"]},
                "name": {"type": "string", "description": "Short name (create)"},
                "schedule": {"type": "string", "description": "In the user's time zone: a cron expression such as "
                             "\"0 8 * * 1-5\", or a date such as \"2026-01-31 18:00\" to run once (create, update)"},
                "prompt": {"type": "string", "description": "What to do at each run (create, update)"},
                "command": {"type": "string", "description": "Instead of a prompt: a bash command, run in the "
                            "workspace, 10 minutes at most (create, update)"},
                "agent": {"type": "string", "enum": ["claude", "agy", "opencode", "codex"],
                          "description": "Only if the user wants a given agent (create)"},
                "ring": {"type": "boolean", "description": "Whether the phone rings for a result. By default, only for "
                         "one-off tasks and commands: set it for a recurring reminder or alert (create, update)"},
                "id": {"type": "string", "description": "The task's id, from list (every other action)"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "telegram_send",
        "description": "Send the user a progress message or a file now, during long work. Your final answer is sent "
                       "anyway: do not repeat it here.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "file": {"type": "string", "description": "Absolute path"}},
        },
    },
    {
        "name": "ask_user",
        "description": "Ask the user a question on Telegram and wait for the answer, 10 minutes at most. No answer "
                       "means no. Required before anything destructive, irreversible, paid or visible from outside.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "Buttons, 8 at most"},
            },
            "required": ["question"],
        },
    },
]

_write_lock = threading.Lock()


def main() -> None:
    agent, paths = sys.argv[1], Paths(Path(sys.argv[2]))
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            _send({"id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if message.get("method") == "tools/call":
            # A question waits for minutes: other requests must still be answered meanwhile.
            threading.Thread(target=_call_tool, args=(agent, paths, message), daemon=True).start()
        elif "id" in message and "method" in message:
            _send({"id": message["id"], **_answer(message)})


def _answer(message: dict[str, Any]) -> dict[str, Any]:
    method = message["method"]
    if method == "initialize":
        version = (message.get("params") or {}).get("protocolVersion", _PROTOCOL)
        return {"result": {"protocolVersion": version, "capabilities": {"tools": {}},
                           "serverInfo": {"name": "subpilot", "version": "1"}}}
    if method == "tools/list":
        return {"result": {"tools": TOOLS}}
    if method == "ping":
        return {"result": {}}
    return {"error": {"code": -32601, "message": f"Method not found: {method}"}}


def _call_tool(agent: str, paths: Paths, message: dict[str, Any]) -> None:
    params = message.get("params") or {}
    try:
        answer = request(paths.socket, {
            "op": params.get("name"), "agent": agent, "run": os.environ.get("SUBPILOT_RUN", ""),
            "arguments": params.get("arguments") or {}}, _TIMEOUT_S)
        text, failed = str(answer.get("error") or answer.get("text")), "error" in answer
    except (OSError, ValueError) as error:
        text, failed = f"subpilot cannot be reached: {error}", True
    _send({"id": message.get("id"), "result": {"content": [{"type": "text", "text": text}], "isError": failed}})


def _send(message: dict[str, Any]) -> None:
    with _write_lock:
        print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


if __name__ == "__main__":
    main()
