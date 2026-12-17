"""opencode v2 (`opencode run`)."""

import re
from datetime import datetime
from typing import Any, ClassVar

from ..config import Config
from ..paths import Paths
from ..run import Failure, Run
from .base import Backend, describe

_NO_VARIANT = re.compile(r"Variant unavailable for (\S+): (\S+)")


class OpenCode(Backend):
    name = "opencode"
    label = "opencode"
    mark = "⌬"
    can_fork = True
    installer = "https://opencode.ai/v2/install"
    oldest_version = 2
    # Accounts that sign in with a link. API keys need opencode's own terminal.
    logins: ClassVar = {
        "OpenCode": ("auth", "login", "--standalone", "opencode", "--method", "device"),
        "ChatGPT": ("auth", "login", "--standalone", "openai", "--method", "chatgpt-headless"),
        "GitHub Copilot": ("auth", "login", "--standalone", "github-copilot", "--answer", "deploymentType=github.com"),
        "xAI": ("auth", "login", "--standalone", "xai", "--method", "device"),
    }
    update_command = ("upgrade",)
    failures = (
        (Failure.TRANSIENT, _NO_VARIANT),  # run again without the effort, see on_event
        (Failure.LOST, re.compile(r"Session not found|context.{0,20}(?:overflow|exceeded|too long)", re.I)),
        (Failure.QUOTA, re.compile(r"provider\.(?:quota|rate-limit|free-limit|go-limit)|rate.?limit|usage limit|quota"
                                   r"|Insufficient Balance|HTTP 4(?:29|02)", re.I)),
        (Failure.LOGIN, re.compile(r"provider\.auth|HTTP 401|invalid api key|authentication", re.I)),
        (Failure.TRANSIENT, re.compile(r"HTTP 5\d\d|overloaded|ECONNRESET|socket hang up|fetch failed|timed? ?out",
                                       re.I)),
    )

    def __init__(self, config: Config, paths: Paths) -> None:
        super().__init__(config, paths)
        self._missing_variants: set[str] = set()  # "model#effort" that opencode refused

    async def command(self, run: Run, prompt: str) -> tuple[list[str], str | None]:
        arguments = ["run", "--standalone", "--format", "json", "--auto"]
        if run.model:
            # The effort can only be given with a model.
            with_effort = f"{run.model}#{run.effort}"
            plain = not run.effort or "#" in run.model or with_effort in self._missing_variants
            arguments += ["--model", run.model if plain else with_effort]
        if run.session:
            arguments += ["--session", run.session]
            if run.fork:
                arguments.append("--fork")
        else:
            # Without a title, opencode asks the model for one.
            arguments += ["--title", f"Telegram {datetime.now():%Y-%m-%d %H:%M}"]
        return [*arguments, *self.settings.extra_args], prompt

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        return {**env, "OPENCODE_DISABLE_CLAUDE_CODE": "1"}

    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        kind, part = event.get("type"), event.get("part") or {}
        run.session_id = run.session_id or event.get("sessionID") or None
        if kind == "step_start":
            run.step += 1
            run.settled = False
        elif kind == "text":
            separator = "\n\n" if run.texts.get(run.step) else ""
            run.add_text(separator + str(part.get("text") or ""))
        elif kind == "tool_use":
            state = part.get("state") or {}
            run.tool_ended(str(part.get("id")), ok=state.get("status") != "error",
                           description=describe(part.get("tool"), state.get("input")))
            run.at_boundary = False  # other calls of the same step may still run
        elif kind == "step_finish":
            if part.get("reason") == "tool-calls":
                run.at_boundary = True
            else:
                run.finish(True, run.texts.get(run.step, ""))
        elif kind == "background_wait":
            # opencode waits for its background jobs. A shell may be a server that never ends: only wait for agents.
            run.settled = run.settled and all(job.get("kind") == "shell" for job in event.get("jobs") or ())
        elif kind == "error":
            self._on_error(run, event.get("error") or {})

    def _on_error(self, run: Run, error: dict[str, Any]) -> None:
        text = f"{error.get('message') or 'unknown error'} ({error.get('type')})"
        if error.get("status"):
            text += f" HTTP {error['status']}"
        if missing := _NO_VARIANT.search(text):
            self._missing_variants.add(f"{missing[1]}#{missing[2]}")
        run.finish(False, error=text)

    async def login_problem(self) -> str:
        return "" if await self.models(fresh=True) else "no model available: send /login to the bot"

    async def list_models(self) -> dict[str, str]:
        code, output = await self.query("models", "--standalone")
        lines = [line.strip() for line in output.splitlines()] if code == 0 else []
        return {line: line for line in lines if re.fullmatch(r"\S+/\S+", line)}
