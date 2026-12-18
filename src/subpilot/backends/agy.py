"""Antigravity (`agy -p`)."""

import json
import re
from typing import Any, ClassVar

from ..process import ANSI
from ..run import Failure, Run
from ..usage import Context, Window, count
from .base import Backend, describe

_MAX_ARGUMENT = 100_000  # bytes: Linux limits one argument to 128 KiB

# Some model ids carry the effort (gemini-3.8-flash-high), and --effort conflicts with those.
_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
_EFFORT_LABEL = re.compile(r"[\s-]+\(?(?:low|medium|high|xhigh|max|extra(?:[ -]high)?)\)?$", re.I)
# Google out of capacity for a model, or an answer blocked by its filter: agy then reports the following turns of the
# conversation as failed with that same error, although their answer is there.
_STALE_ERROR = re.compile(r"No capacity available|blocked by content safety filters", re.I)
# Gemini sometimes writes its reasoning in the answer, after a line "thought".
_THOUGHT = re.compile(r"^\s*thought\s*\n", re.I)


class Agy(Backend):
    name = "agy"
    label = "Antigravity"
    mark = "🛸"
    hears_audio = True
    expands_commands = True
    installer = "https://antigravity.google/cli/install.sh"
    suggestions: ClassVar = {
        "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
        "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
        "gemini-4-neon-high": "Gemini 4 Neon (High)",
    }
    logins: ClassVar = {"Google": ("login", "--no-browser")}
    login_takes_code = True
    forwarded = ("compact", "goal", "boost", "swarm")
    failures = (
        (Failure.TRANSIENT, re.compile(r"No capacity available|not logged into Antigravity|code 500", re.I)),
        (Failure.QUOTA, re.compile(r"RESOURCE_EXHAUSTED|quota|rate.?limit|code 429", re.I)),
        # A long conversation ends in a permanent 503, while a new one answers.
        (Failure.SATURATED, re.compile(r"UNAVAILABLE|code 503")),
        (Failure.LOST, re.compile(r"conversation .*not found|no such conversation", re.I)),
        (Failure.LOGIN, re.compile(r"authentication (?:required|failed)|sign in", re.I)),
    )

    async def command(self, run: Run, prompt: str) -> tuple[list[str], str | None]:
        # Trust the workspace for this run: agy ignores the generated files of a folder it does not trust.
        trust = json.dumps({"trustedWorkspaces": [str(self.paths.workspace)]})
        arguments = ["--dangerously-skip-permissions", "--output-format", "stream-json", "--settings", trust]
        model, effort = await self._model_and_effort(run.model, run.effort)
        if model:
            arguments += ["--model", model]
        if effort:
            arguments += ["--effort", effort]
        if run.session:
            arguments += ["--conversation", run.session]
        arguments += self.settings.extra_args
        if len(prompt.encode()) > _MAX_ARGUMENT:
            line = json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
            return [*arguments, "--input-format", "stream-json"], line
        return [*arguments, f"-p={prompt}"], None

    def model_name(self, name: str) -> str:
        return _EFFORT_SUFFIX.sub("", name)

    def model_choices(self, models: dict[str, str]) -> dict[str, str]:
        choices: dict[str, str] = {}
        for name, label in models.items():
            family = self.model_name(name)
            choices.setdefault(family, _EFFORT_LABEL.sub("", label) if family != name else label)
        return dict(sorted(choices.items(), key=lambda item: item[1].casefold()))

    async def _model_and_effort(self, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
        if not model:
            return model, effort
        family = self.model_name(model)
        if family != model and not effort:
            return model, None
        models = await self.models() or self.last_models or self.suggestions
        variants = [name for name in models if name != family and self.model_name(name) == family]
        if effort and f"{family}-{effort}" in variants:
            return f"{family}-{effort}", None
        if family != model:
            return model, None
        if not variants or family in models:
            return model, effort
        medium = f"{family}-medium"
        return (medium if medium in variants else variants[0]), None

    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "init":
            run.session_id = event.get("conversation_id") or run.session_id
            run.context.model = str((event.get("init") or {}).get("model") or "")
        elif kind == "step_update":
            self._on_step(run, event.get("step_update") or {})
        elif kind == "result":
            self._on_result(run, event.get("result") or {})

    def _on_step(self, run: Run, step: dict[str, Any]) -> None:
        kind, state = step.get("step_type"), step.get("state")
        index = int(step.get("step_index") or 0)
        if kind == "checkpoint" and state == "DONE":
            run.compacted = True
            run.context = Context(run.context.model)
        elif kind == "agent_response":
            usage = step.get("usage")
            if isinstance(usage, dict) and (tokens := count(usage.get("input_tokens"))) is not None:
                run.context = Context(run.context.model, tokens + (count(usage.get("output_tokens")) or 0),
                                      count(usage.get("context_window")), estimated=True)
            if step.get("text_delta"):
                run.step = index
                run.add_text(step["text_delta"])
        elif kind == "tool":
            info = step.get("tool_info") or {}
            description = describe(info.get("name") or step.get("tool_name"), info.get("parameters"))
            if state == "ACTIVE":
                run.tool_started(str(index), description)
            elif state in ("DONE", "ERROR"):
                run.tool_ended(str(index), ok=state == "DONE" and not info.get("error"), description=description)

    def _on_result(self, run: Run, result: dict[str, Any]) -> None:
        text, error = str(result.get("response") or ""), str(result.get("error") or "")
        answered = bool(text.strip()) and bool(_STALE_ERROR.search(error))
        # After a successful /compact too, agy repeats the conversation's last error.
        answered = answered or (run.compacted and run.prompt.startswith("/compact"))
        if result.get("status") != "SUCCESS" and not answered:
            run.finish(False, error=error or str(result.get("status")))
            return
        if _THOUGHT.match(text):
            steps = [step for _, step in sorted(run.texts.items()) if step.strip()]
            if steps and not _THOUGHT.match(steps[-1]):  # the reasoning has a step of its own: drop it
                text = "\n\n".join(step.strip() for step in steps if not _THOUGHT.match(step))
        run.finish(True, text)

    def leaked_reasoning(self, run: Run) -> bool:
        return run.result is not None and bool(_THOUGHT.match(run.result.text + "\n"))

    async def list_models(self) -> dict[str, str]:
        code, output = await self.query("models", timeout=8)
        models = {}
        for line in ANSI.sub("", output).splitlines() if code == 0 else ():
            fields = line.strip(" │|*").split(maxsplit=1)
            if fields and re.fullmatch(r"[a-z0-9]+-[\w.-]+|orchestrator", fields[0]):
                label = fields[1].strip(" │|").split("\t")[0] if len(fields) > 1 else ""
                models[fields[0]] = label or fields[0]
        return models

    async def login_problem(self) -> str:
        code, output = await self.query("models")
        reason = output.splitlines()[-1][:120] if output else f"exit code {code}"
        return "" if code == 0 else f"not logged in: send /login to the bot ({reason})"

    async def usage(self, reported: Any) -> list[Window]:
        code, output = await self.query("usage", "--json", timeout=8)
        groups = _find_groups(json.loads(output)) if code == 0 else []
        return [Window(f"{group['name']}: {bucket['window']}", 100 * (1 - float(bucket["remaining_fraction"])),
                       bucket.get("reset_time") or bucket.get("resets_at") or bucket.get("reset_at"))
                for group in groups for bucket in group.get("buckets") or ()
                if bucket.get("remaining_fraction") is not None]


def _find_groups(data: Any) -> list[dict[str, Any]]:
    """The quota groups, wherever this version of agy nests them."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("groups"), list):
        return list(data["groups"])
    return next((groups for value in data.values() if (groups := _find_groups(value))), [])
