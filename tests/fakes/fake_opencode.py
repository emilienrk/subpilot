"""Stand-in for opencode v2: the events of `opencode run --format json`, as recorded from 2.5.1."""

import json
import sys
import uuid
from pathlib import Path

from common import answer, emit, log, login, mode, option, pause_for


def main() -> None:
    arguments = sys.argv[1:]
    if arguments == ["--version"]:
        print("1.18.35" if mode("opencode") == "old" else "2.6.0")
        return
    if arguments[:2] == ["auth", "login"]:
        login("opencode", "●  Enter code: F421-CE83\n│\n●  https://login.example/device\n│\n◇  Waiting for authorization...",
              with_code=False)
        return
    if arguments[0] == "models":
        if mode("opencode") == "logged-out":
            return
        print("test/one\ntest/two")
        return
    if arguments == ["upgrade"]:
        return
    if arguments == ["api", "GET", "/api/experimental/usage/limits", "--standalone"]:
        if mode("opencode") == "no-go":
            emit({"data": {"budgets": []}})
        else:
            emit({"data": {"go": {"weekly": {"percent": 35, "resetsAt": 1893456000000}}}})
        return
    if arguments[:2] == ["api", "GET"] and arguments[2].endswith("/context/usage"):
        assert arguments[2].startswith("/api/experimental/session/ses_")
        if mode("opencode") == "no-context":
            sys.exit(1)
        emit({"data": {"window": {"measured": 12000, "limit": 24000, "model": {"id": "one", "providerID": "test"}}}})
        return
    prompt, given, fork = sys.stdin.read(), option("--session"), "--fork" in arguments
    log("opencode", prompt, given, fork=fork)
    session = given if given and not fork else f"ses_{uuid.uuid4().hex[:26]}"

    def event(kind: str, **more: object) -> None:
        emit({"type": kind, "timestamp": 1, "sessionID": session, **more})

    def finish(reason: str) -> None:
        event("step_finish", part={"type": "step-finish", "reason": reason, "cost": 0,
                                   "tokens": {"input": 10, "output": 5, "reasoning": 0, "cache": {"read": 0, "write": 0}}})

    current = mode("opencode")
    if current == "lost" and given:
        session = ""
        event("error", error={"type": "unknown", "message": "Session not found"})
        sys.exit(1)
    if current == "quota":
        event("step_start", part={"type": "step-start"})
        event("error", error={"type": "provider.quota", "message": "You exceeded your current quota", "status": 429})
        sys.exit(1)
    model = option("--model") or ""
    if current == "no-variant" and "#" in model:
        name, _, variant = model.partition("#")
        event("error", error={"type": "provider.no-route", "message": f"Variant unavailable for {name}: {variant}"})
        sys.exit(1)
    event("step_start", part={"type": "step-start"})
    event("text", part={"type": "text", "text": "Looking."})
    pause_for({"slow": 60, "steer": 1.5}.get(current, 0.05))
    event("tool_use", part={"type": "tool", "id": "call_1", "tool": "shell", "state": {
        "status": "completed", "input": {"command": "ls projects"}, "output": "x"}})
    finish("tool-calls")
    if current == "steer" and "while you were working" not in prompt:
        pause_for(20)
    server = json.loads(Path(".opencode/opencode.json").read_text())["mcp"]["servers"]["subpilot"]["command"]
    event("step_start", part={"type": "step-start"})
    text = answer(prompt, {"command": server[0], "args": server[1:]})
    event("text", part={"type": "text", "text": text})
    finish("stop")
    if current == "background":
        event("background_wait", jobs=[{"id": "j1", "kind": "shell", "title": "server"}])
        pause_for(60)


main()
