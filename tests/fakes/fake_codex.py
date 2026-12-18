"""Stand-in for Codex: the events of `codex exec --json`, as recorded from 0.177.4."""

import json
import sys
import uuid
from pathlib import Path

from common import answer, emit, log, login, mode, pause_for, toml_server


def main() -> None:
    arguments = sys.argv[1:]
    if arguments == ["--version"]:
        print("codex-cli 0.178.0")
        return
    if arguments == ["login", "status"]:
        sys.exit(1 if mode("codex") == "logged-out" else 0)
    if arguments == ["login", "--device-auth"]:
        login("codex", "1. Open this link\n   \x1b[94mhttps://login.example/device\x1b[0m\n2. Enter this one-time code\n"
                       "   \x1b[94m6VSI-GCVPT\x1b[0m\n", with_code=False)
        return
    if arguments == ["update"]:
        if mode("codex") == "update-waits":
            pause_for(60)
        return
    if arguments == ["app-server"]:
        hello = json.loads(sys.stdin.readline())
        assert hello["method"] == "initialize"
        emit({"id": hello["id"], "result": {}})
        assert json.loads(sys.stdin.readline())["method"] == "initialized"
        request = json.loads(sys.stdin.readline())
        assert request["method"] == "account/rateLimits/read"
        emit({"method": "account/updated"})
        emit({"id": request["id"], "result": {"rateLimits": {
            "primary": {"usedPercent": 68, "windowDurationMins": 300, "resetsAt": 1893456000},
            "secondary": {"usedPercent": 0, "windowDurationMins": 10080}}}})
        return
    if arguments == ["debug", "models"]:
        print("WARNING: proceeding {anyway}")
        print(json.dumps({"models": [{"slug": "gpt-x", "display_name": "GPT X", "visibility": "list"},
                                     {"slug": "internal", "display_name": "Internal", "visibility": "hide"}]}))
        return
    prompt = sys.stdin.read()
    resumed = arguments[2] if arguments[1] == "resume" else None
    log("codex", prompt, resumed)
    current = mode("codex")
    if current == "lost" and resumed:
        print(f"Error: thread/resume: thread/resume failed: no rollout found for thread id {resumed} (code -32600)")
        sys.exit(1)
    emit({"type": "thread.started", "thread_id": resumed or str(uuid.uuid4())})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "only a warning"}})
    emit({"type": "turn.started"})
    if current == "quota":
        emit({"type": "error", "message": "Quota exceeded. Check your plan and billing details."})
        emit({"type": "turn.failed", "error": {"message": "Quota exceeded. Check your plan and billing details."}})
        sys.exit(1)
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "Looking."}})
    call = {"id": "item_2", "type": "command_execution", "command": "bash -lc 'ls projects'"}
    emit({"type": "item.started", "item": {**call, "exit_code": None, "status": "in_progress"}})
    pause_for({"slow": 60, "steer": 1.5}.get(current, 0.05))
    emit({"type": "item.completed", "item": {**call, "exit_code": 0, "status": "completed"}})
    if current == "quota-after-action":
        emit({"type": "turn.failed", "error": {"message": "Quota exceeded"}})
        sys.exit(1)
    if current == "steer" and "while you were working" not in prompt:
        pause_for(20)
    text = answer(prompt, toml_server(Path(".codex/config.toml").read_text()))
    emit({"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})


main()
