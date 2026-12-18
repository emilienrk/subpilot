"""Claude Code (`claude -p`)."""

import contextlib
import json
import os
import re
from typing import Any, ClassVar

from ..agent_files import claude_mcp_config, claude_settings
from ..run import Failure, Run
from ..usage import Context, Window, count
from .base import Backend, describe

# Tools that need a person in front of the terminal, or that die with the process.
_DISALLOWED = ("AskUserQuestion", "EnterPlanMode", "ExitPlanMode", "CronCreate", "CronDelete", "CronList",
               "ScheduleWakeup", "RemoteTrigger", "PushNotification")
_WINDOWS = {"five_hour": "5 h", "seven_day": "week"}


class Claude(Backend):
    name = "claude"
    label = "Claude"
    mark = "✳️"
    live_input = True
    can_fork = True
    expands_commands = True
    installer = "https://claude.ai/install.sh"
    logins: ClassVar = {"Claude": ("auth", "login")}
    login_takes_code = True
    forwarded = ("compact", "code-review", "security-review", "goal")
    failures = (
        (Failure.LOST, re.compile(r"No conversation found with session ID|prompt is too long", re.I)),
        (Failure.QUOTA, re.compile(r"usage limit|limit reached|hit your .*limit|rate.?limit|\b429\b", re.I)),
        (Failure.LOGIN, re.compile(r"/login|not logged in|invalid api key|OAuth|authentication|\b401\b", re.I)),
        (Failure.TRANSIENT, re.compile(r"overloaded|\b529\b|API Error: 5\d\d|ECONNRESET|socket hang up|fetch failed",
                                       re.I)),
    )

    async def command(self, run: Run, prompt: str) -> tuple[list[str], str | None]:
        arguments = [
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--permission-mode", "bypassPermissions", "--setting-sources", "project",
            "--strict-mcp-config", "--mcp-config", str(claude_mcp_config(self.paths)),
            "--settings", str(claude_settings(self.paths)), "--disallowedTools", ",".join(_DISALLOWED)]
        if run.model:
            arguments += ["--model", run.model]
        if run.effort and run.effort != "none":
            arguments += ["--effort", run.effort]
        if run.session:
            arguments += ["--resume", run.session]
        if run.fork:
            arguments.append("--fork-session")
        return [*arguments, *self.settings.extra_args], self.input_line(prompt)

    def input_line(self, prompt: str) -> str:
        return json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n"

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        return {**env, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            run.session_id = event.get("session_id")
            run.settled = False  # a message sent at the very end of a turn gets a turn of its own
        elif kind == "system" and event.get("subtype") == "compact_boundary":
            run.compacted = True
            run.context = Context()
        elif kind == "stream_event" and not event.get("parent_tool_use_id"):
            inner = event.get("event") or {}
            if inner.get("type") == "message_start":
                run.step += 1
                run.settled = False
            elif (inner.get("delta") or {}).get("type") == "text_delta":
                run.add_text(inner["delta"].get("text", ""))
        elif kind == "assistant":
            if not event.get("parent_tool_use_id"):
                message = event.get("message") or {}
                usage = message.get("usage")
                if isinstance(usage, dict) and count(usage.get("input_tokens")) is not None:
                    keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
                    tokens = sum(count(usage.get(key)) or 0 for key in keys)
                    run.context = Context(str(message.get("model") or ""), tokens, estimated=True)
            for block in _blocks(event, "tool_use"):
                run.tool_started(str(block.get("id")), describe(block.get("name"), block.get("input")))
        elif kind == "user":
            for block in _blocks(event, "tool_result"):
                if block.get("tool_use_id") in run.open_tools:
                    run.tool_ended(block["tool_use_id"], ok=not block.get("is_error"))
        elif kind == "rate_limit_event":
            run.usage = event.get("rate_limit_info")
        elif kind == "result":
            self._on_result(run, event)

    def _on_result(self, run: Run, event: dict[str, Any]) -> None:
        models = event.get("modelUsage")
        if isinstance(models, dict):
            model = models.get(run.context.model)
            if isinstance(model, dict):
                run.context.limit = count(model.get("contextWindow"))
        text = str(event.get("result") or "")
        if event.get("is_error") or event.get("subtype") != "success":
            errors = "; ".join(str(error) for error in event.get("errors") or ())
            run.finish(False, error=errors or text or str(event.get("subtype")))
        elif run.result is not None and run.result.ok and run.result.text:
            run.finish(True, f"{run.result.text}\n\n{text}")
        else:
            run.finish(True, text)

    async def login_problem(self) -> str:
        if os.geteuid() == 0:
            return "it refuses to work unattended as root: run subpilot as a normal user"
        _, output = await self.query("auth", "status")
        try:
            logged_in = json.loads(output).get("loggedIn")
        except (ValueError, AttributeError):
            return "`claude auth status` failed"
        return "" if logged_in else "not logged in: send /login to the bot"

    async def list_models(self) -> dict[str, str]:
        # The handshake of a session holds the list. Without a message after it, no turn begins.
        hello = json.dumps({"type": "control_request", "request_id": "1", "request": {"subtype": "initialize"}})
        _, output = await self.query(
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--setting-sources", "project", "--strict-mcp-config", stdin=hello + "\n")
        for line in output.splitlines():
            with contextlib.suppress(ValueError, AttributeError):
                models = json.loads(line).get("response", {}).get("response", {}).get("models", [])
                if models:
                    return {model["value"]: model["displayName"] for model in models if model["value"] != "default"}
        return {}

    async def knows_model(self, name: str) -> bool:
        return name.startswith("claude-") or await super().knows_model(name)

    async def usage(self, reported: Any) -> list[Window]:
        windows = (reported or {}).get("unifiedWindows") or {}
        if not windows and reported and "utilization" in reported:
            windows = {reported.get("rateLimitType") or "limit": reported}
        return [Window(_WINDOWS.get(name, name), 100 * float(window["utilization"]), window.get("resetsAt"))
                for name, window in windows.items() if window.get("utilization") is not None]


def _blocks(event: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    content = (event.get("message") or {}).get("content")
    return [block for block in content if block.get("type") == kind] if isinstance(content, list) else []
