"""Stand-in for Antigravity: the stream-json events of `agy -p`."""

import json
import sys
import uuid
from pathlib import Path

from common import answer, emit, log, login, mode, once, option, pause_for

CAPACITY = "API error (attempt 1): UNAVAILABLE (code 503): No capacity available for model x on the server"
SATURATED = "API error (attempt 1): UNAVAILABLE (code 503)"


def step(index: int, kind: str, state: str = "DONE", **more: object) -> None:
    emit({"event": "step_update", "step_update": {"step_index": index, "step_type": kind, "state": state, **more}})


def result(conversation: str, text: str = "", error: str = "") -> None:
    emit({"event": "result", "result": {"conversation_id": conversation, "status": "ERROR" if error else "SUCCESS",
                                        "response": text, "error": error}})


def main() -> None:
    arguments = sys.argv[1:]
    if arguments == ["--version"]:
        print("1.5.30")
        return
    if arguments == ["login", "--no-browser"]:
        login("agy", "Open this URL:\n\n  https://login.example/agy\n\nPaste the authorization code:", with_code=True)
        return
    if arguments == ["models"]:
        if mode("agy") == "logged-out":
            sys.exit("Error: Please sign in")
        print("Fetching available models...")
        if mode("agy") == "columns":
            print("  ID                 Name\n  \x1b[32mgemini-test\x1b[0m    Gemini Test\n  gemini-next")
            return
        if mode("agy") == "empty":
            return
        if mode("agy") == "variants":
            print("gemini-test-high\tGemini Test (High)\ngemini-test-low\tGemini Test (Low)")
            print("gemini-plus-xhigh\tGemini Plus (Extra High)\ngemini-plus-medium\tGemini Plus (Medium)")
            print("gemini-next-low\norchestrator\tOrchestrator")
            return
        print("gemini-3.8-flash-high\tGemini 3.8 Flash (High)\ngemini-3.8-flash-low\tGemini 3.8 Flash (Low)")
        return
    if arguments[:1] == ["usage"]:
        if mode("agy") == "bad-usage":
            print('{"groups": [{"name": "Gemini", "buckets": [{"window": "weekly"}]}]}')
            return
        print(json.dumps({"command": {"data": {"groups": [
            {"name": "Gemini", "buckets": [{"window": "weekly", "remaining_fraction": 0.73}]}]}}}))
        return
    if arguments == ["update"]:
        return
    prompt = next((a[3:] for a in arguments if a.startswith("-p=")), None)
    if prompt is None:
        prompt = json.loads(sys.stdin.readline())["message"]["content"]
    resumed = option("--conversation")
    log("agy", prompt, resumed)
    conversation = resumed or str(uuid.uuid4())
    emit({"event": "init", "conversation_id": conversation, "init": {}})
    current = mode("agy")
    if prompt == "/compact":
        step(1, "checkpoint")
        return result(conversation, error=SATURATED)  # agy reports the conversation's last error
    if current == "quota":
        return result(conversation, error="RESOURCE_EXHAUSTED (code 429): quota")
    if current == "saturated" and resumed and once("agy-saturated"):
        return result(conversation, error=SATURATED)
    if current == "saturated-for-ever" and resumed:
        return result(conversation, error=SATURATED)
    if current == "capacity-once" and once("agy-capacity"):
        return result(conversation, error=CAPACITY)
    if current == "stale-error":
        return result(conversation, text="the answer is there", error=CAPACITY)
    if current == "thought":
        step(1, "agent_response", text_delta="thought\nLet me think.\n")
        step(2, "agent_response", text_delta="The answer.")
        return result(conversation, text="thought\nLet me think.\nThe answer.")
    if current == "thought-glued" and "internal reasoning" not in prompt:
        return result(conversation, text="thought\nLet me think. The answer.")
    step(1, "agent_response", text_delta="Looking.")
    call = {"tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls projects"}}}
    step(2, "tool", "ACTIVE", **call)
    pause_for({"slow": 60, "steer": 1.5}.get(current, 0.05))
    step(2, "tool", **call)
    if current == "steer" and "while you were working" not in prompt:
        pause_for(20)  # more work after that action: a new message pauses it there
    server = json.loads(Path(".agents/mcp_config.json").read_text())["mcpServers"]["subpilot"]
    text = answer(prompt, server)
    step(3, "agent_response", text_delta=text, usage={"input_tokens": 3000, "output_tokens": 500, "cache_read_tokens": 2000})
    result(conversation, text)


main()
