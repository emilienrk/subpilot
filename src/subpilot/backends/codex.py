"""Codex (`codex exec`)."""

import json
import re
from typing import Any, ClassVar

from ..run import Failure, Run
from .base import Backend, describe

_TOOLS = ("command_execution", "file_change", "mcp_tool_call", "web_search")


class Codex(Backend):
    name = "codex"
    label = "Codex"
    mark = "🌀"
    installer = "https://chatgpt.com/codex/install.sh"
    logins: ClassVar = {"ChatGPT": ("login", "--device-auth")}
    failures = (
        (Failure.LOST, re.compile(r"no rollout found|thread/resume failed|context.{0,20}(?:window|length)", re.I)),
        (Failure.QUOTA, re.compile(r"usage limit|quota|rate.?limit|\b429\b", re.I)),
        (Failure.LOGIN, re.compile(r"not logged in|codex login|\b401\b|unauthorized", re.I)),
        (Failure.TRANSIENT, re.compile(r"stream disconnected|\b5\d\d\b|overloaded|at capacity|timed? ?out", re.I)),
    )

    async def command(self, run: Run, prompt: str) -> tuple[list[str], str | None]:
        # The workspace is trusted for this run only, so codex reads the generated .codex files. The user's own
        # config.toml stays out: subpilot is the only place where agents are configured.
        trust = f'projects={{{json.dumps(str(self.paths.workspace))}={{trust_level="trusted"}}}}'
        arguments = ["exec", *(["resume", run.session] if run.session else []), "--json", "--skip-git-repo-check",
                     "--ignore-user-config", "-c", trust,
                     "--dangerously-bypass-approvals-and-sandbox"]
        if run.model:
            arguments += ["-m", run.model]
        if run.effort:
            arguments += ["-c", f'model_reasoning_effort="{run.effort}"']
        return [*arguments, *self.settings.extra_args, "-"], prompt

    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        kind, item = event.get("type"), event.get("item") or {}
        if kind == "thread.started":
            run.session_id = event.get("thread_id")
        elif kind == "item.started" and item.get("type") in _TOOLS:
            run.tool_started(str(item.get("id")), _describe_item(item))
        elif kind == "item.completed" and item.get("type") in _TOOLS:
            ok = item.get("status") != "failed" and not item.get("exit_code") and not item.get("error")
            run.tool_ended(str(item.get("id")), ok=ok, description=_describe_item(item))
        elif kind == "item.completed" and item.get("type") == "agent_message":
            run.step += 1
            run.add_text(str(item.get("text") or ""))
        elif kind == "turn.completed":
            run.finish(True, run.texts.get(run.step, ""))
        elif kind == "turn.failed":
            run.finish(False, error=str((event.get("error") or {}).get("message") or "the turn failed"))
        # An `error` event, or an item of type `error`, is only a warning: a failed turn ends with turn.failed.

    async def login_problem(self) -> str:
        code, _ = await self.query("login", "status")
        return "" if code == 0 else "not logged in: send /login to the bot"

    async def list_models(self) -> dict[str, str]:
        _, output = await self.query("debug", "models")
        try:
            start = max(output.find('{"models"'), 0)  # after its warnings
            models = json.JSONDecoder().raw_decode(output, start)[0]["models"]
            return {model["slug"]: model["display_name"] for model in models if model["visibility"] == "list"}
        except (ValueError, KeyError, TypeError):
            return {}


def _describe_item(item: dict[str, Any]) -> str:
    kind = item.get("type")
    if kind == "command_execution":
        return describe("shell", item)
    if kind == "mcp_tool_call":
        return describe(f"{item.get('server')}.{item.get('tool')}", item.get("arguments"))
    if kind == "file_change":
        return describe("edit", (item.get("changes") or [{}])[0])
    return describe("search", item)
