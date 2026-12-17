"""The approval hook that the agents run before a shell command: python -m subpilot.hook <agent> <home>.

It reads the tool call on stdin, asks the daemon, and answers in the agent's own format. When the daemon cannot be
reached, commands that need an approval are denied."""

import json
import os
import sys
from pathlib import Path

from .approvals import command_in, matching_pattern
from .ipc import request
from .paths import Paths

_TIMEOUT_S = 650  # a little less than the agents' own limit for a hook


def main() -> None:
    agent, paths = sys.argv[1], Paths(Path(sys.argv[2]))
    try:
        call = json.load(sys.stdin)
        # agy nests the call and names its arguments differently.
        tool_input = (call.get("toolCall") or {}).get("args") or call.get("tool_input")
        reason = _reason_to_deny(agent, paths, command_in(tool_input))
    except Exception as error:
        reason = f"The approval hook failed: {error!r}"
    print(json.dumps(_answer(agent, reason)))


def _reason_to_deny(agent: str, paths: Paths, command: str) -> str:
    if not command:
        return ""
    try:
        answer = request(paths.socket, {"op": "approve", "agent": agent, "run": os.environ.get("SUBPILOT_RUN", ""),
                                        "command": command}, _TIMEOUT_S)
        return str(answer["error"] if "error" in answer else answer["deny"])
    except (OSError, ValueError, KeyError):
        return _reason_without_daemon(paths, command)


def _reason_without_daemon(paths: Paths, command: str) -> str:
    from .config import load  # slow to import, and rarely needed

    if matching_pattern(load(paths).approval_patterns, command):
        return "This command needs the user's approval, and subpilot cannot be reached to ask for it."
    return ""


def _answer(agent: str, reason: str) -> dict[str, object]:
    if agent in ("claude", "codex"):
        if not reason:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}
    return {"decision": "deny", "reason": reason} if reason else {"decision": "allow"}


if __name__ == "__main__":
    main()
