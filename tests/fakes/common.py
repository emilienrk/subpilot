"""What the fake CLIs share: the mode set by the test, the log of calls, and real use of the generated files.

The prompt drives the fake: `SAY x` answers x, `RUN x` runs x through the approval hook, `TOOL name {json}` calls the
subpilot MCP server, `WRITE file text` writes in the workspace. Anything else is echoed."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

DIRECTORY = Path(os.environ["FAKE_DIR"])


def mode(agent: str) -> str:
    file = DIRECTORY / f"{agent}.mode"
    return file.read_text() if file.exists() else "ok"


def once(name: str) -> bool:
    """True the first time only."""
    marker = DIRECTORY / f"{name}.once"
    if marker.exists():
        return False
    marker.touch()
    return True


def log(agent: str, prompt: str, session: str | None, **more: object) -> None:
    entry = {"agent": agent, "args": sys.argv[1:], "prompt": prompt, "session": session, "env": dict(os.environ),
             "cwd": os.getcwd(), **more}
    with (DIRECTORY / "calls.jsonl").open("a") as file:
        file.write(json.dumps(entry) + "\n")
    if mode(agent) == "crash":
        print("panic: something broke", flush=True)
        sys.exit(2)


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


def login(agent: str, intro: str, with_code: bool) -> None:
    """A login command: the link, then the user's code or the approval of the page."""
    print(intro, flush=True)
    if with_code:
        if sys.stdin.readline().strip() != "good#code":
            print("That code wasn't accepted.")
            sys.exit(1)
    else:
        while not (DIRECTORY / "approved").exists():
            time.sleep(0.05)
    (DIRECTORY / f"{agent}.mode").write_text("ok")


def leave_child() -> None:
    """A background child that keeps our stdout open."""
    subprocess.Popen(["sleep", "30"])


def answer(prompt: str, hook: str, hook_input: callable, server: dict) -> str:
    """Do what the last line of the prompt says, and return the answer."""
    line = prompt.strip().splitlines()[-1] if prompt.strip() else ""
    verb, _, rest = line.partition(" ")
    if verb == "SAY":
        return rest.replace("\\n", "\n")
    if verb == "RUN":
        denied = run_hook(hook, hook_input(rest))
        if not denied:
            with (DIRECTORY / "ran.txt").open("a") as file:
                file.write(rest + "\n")
        return f"DENIED {denied}" if denied else f"RAN {rest}"
    if verb == "TOOL":
        name, _, arguments = rest.partition(" ")
        return call_tool(server, name, json.loads(arguments))
    if verb == "WRITE":
        name, _, text = rest.partition(" ")
        Path(name).parent.mkdir(parents=True, exist_ok=True)
        Path(name).write_text(text)
        return f"WROTE {name}"
    return f"ECHO {line}"


def run_hook(command: str, call: dict) -> str:
    """The reason of the denial, or ""."""
    output = subprocess.run(["sh", "-c", command], input=json.dumps(call), capture_output=True, text=True).stdout
    decision = json.loads(output)
    nested = decision.get("hookSpecificOutput", {})
    if nested.get("permissionDecision") == "deny":
        return nested["permissionDecisionReason"]
    return decision["reason"] if decision.get("decision") == "deny" else ""


def call_tool(server: dict, name: str, arguments: dict) -> str:
    """Speak MCP to the server described by {command, args}."""
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": arguments}}]
    process = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True)
    process.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
    process.stdin.flush()
    for line in process.stdout:
        reply = json.loads(line)
        if reply["id"] == 3:
            process.stdin.close()
            process.wait()
            return reply["result"]["content"][0]["text"]
    return "no answer from the MCP server"


def pause_for(seconds: float) -> None:
    time.sleep(seconds)


def option(name: str) -> str | None:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def toml_server(text: str) -> dict:
    section = text.split("[mcp_servers.subpilot]")[1]
    return {"command": json.loads(re.search(r"^command = (.*)$", section, re.M)[1]),
            "args": json.loads(re.search(r"^args = (.*)$", section, re.M)[1])}
