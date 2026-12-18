"""Stand-in for Claude Code: the stream-json events of `claude -p`."""

import json
import select
import sys
import uuid
from pathlib import Path

from common import DIRECTORY, answer, emit, leave_child, log, login, mode, once, option, pause_for


def result(text: str, session: str, **more: object) -> None:
    emit({"type": "result", "subtype": "success", "is_error": False, "session_id": session, "result": text, **more})


def main() -> None:
    if sys.argv[1:] == ["--version"]:
        print("2.1.352 (Claude Code)" if (DIRECTORY / "claude-updated").exists() else "2.1.351 (Claude Code)")
        return
    if sys.argv[1:] == ["auth", "status"]:
        print(json.dumps({"loggedIn": mode("claude") != "logged-out"}))
        return
    if sys.argv[1:] == ["auth", "login"]:
        login("claude", "Opening browser to sign in…\nIf the browser didn't open, visit:\nhttps://login.example/a?b_c=d_e\n"
                        "Paste code here if prompted > ", with_code=True)
        return
    if sys.argv[1:] == ["update"]:
        if mode("claude") == "updated":
            (DIRECTORY / "claude-updated").touch()
        sys.exit(1 if mode("claude") == "update-fails" else 0)
    first = json.loads(sys.stdin.readline())
    if first["type"] == "control_request":
        models = [("default", "Default"), ("opus", "Opus 5.5"), ("claude-opus-5", "Opus 5")]
        emit({"type": "control_response", "response": {"response": {
            "models": [{"value": name, "displayName": label} for name, label in models]}}})
        return
    prompt = first["message"]["content"]
    resumed, fork = option("--resume"), "--fork-session" in sys.argv
    log("claude", prompt, resumed, fork=fork)
    if mode("claude") == "lost" and resumed:
        emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "",
              "errors": [f"No conversation found with session ID: {resumed}"]})
        sys.exit(1)
    session = resumed if resumed and not fork else str(uuid.uuid4())
    emit({"type": "system", "subtype": "init", "session_id": session})
    emit({"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "unifiedWindows": {"five_hour": {"utilization": 0.42, "resetsAt": 1893456000}}}})
    if mode("claude") == "quota":
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "You've hit your session limit"})
        return
    if mode("claude") == "overloaded" and once("claude-overloaded"):
        emit({"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 529 overloaded"})
        return
    server = json.loads(Path(option("--mcp-config")).read_text())["mcpServers"]["subpilot"]
    emit({"type": "stream_event", "event": {"type": "message_start"}})
    emit({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Looking."}}})
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls projects"}}]}})
    pause_for({"slow": 60, "steer": 1.5, "working": 4}.get(mode("claude"), 0.05))
    emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]}})
    text = answer(prompt, server)
    while mode("claude") == "steer" and select.select([sys.stdin], [], [], 0)[0]:
        text += " ALSO " + json.loads(sys.stdin.readline())["message"]["content"]
    if mode("claude") == "child":
        leave_child()
    emit({"type": "assistant", "message": {"content": [], "model": "claude-test",
          "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 400, "output_tokens": 100}}})
    result(text, session, modelUsage={"claude-test": {"contextWindow": 8000, "inputTokens": 50000}})
    sys.stdin.read()  # like the real one: it exits once its input ends


main()
