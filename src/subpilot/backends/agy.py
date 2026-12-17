"""Antigravity (`agy -p`)."""

import json
import re
import time
from pathlib import Path
from typing import Any

from ..config import Config
from ..paths import Paths
from ..run import Failure, Run
from .base import Backend, describe

_MAX_ARGUMENT = 100_000  # bytes: Linux limits one argument to 128 KiB
_MODELS_TTL_S = 3600
SETTINGS = Path(".gemini/antigravity-cli/settings.json")  # in the home directory

# Some model ids carry the effort (gemini-3.8-flash-high), and --effort conflicts with those.
_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")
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
    forwarded = ("compact", "goal", "boost", "swarm")
    blocking_note = "blocking NOT confirmed: ask for `sudo -n true` and press Deny to test it"
    blocking_confirmed = False
    failures = (
        (Failure.TRANSIENT, re.compile(r"No capacity available|not logged into Antigravity|code 500", re.I)),
        (Failure.QUOTA, re.compile(r"RESOURCE_EXHAUSTED|quota|rate.?limit|code 429", re.I)),
        # A long conversation ends in a permanent 503, while a new one answers.
        (Failure.SATURATED, re.compile(r"UNAVAILABLE|code 503")),
        (Failure.LOST, re.compile(r"conversation .*not found|no such conversation", re.I)),
        (Failure.LOGIN, re.compile(r"authentication (?:required|failed)|sign in", re.I)),
    )

    def __init__(self, config: Config, paths: Paths) -> None:
        super().__init__(config, paths)
        self._models: list[str] = []
        self._models_at = 0.0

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

    async def _model_and_effort(self, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
        if not model or not effort or not _EFFORT_SUFFIX.search(model):
            return model, effort
        sibling = _EFFORT_SUFFIX.sub(f"-{effort}", model)
        return (sibling if sibling in await self.models() else model), None

    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        kind = event.get("event")
        if kind == "init":
            run.session_id = event.get("conversation_id") or run.session_id
        elif kind == "step_update":
            self._on_step(run, event.get("step_update") or {})
        elif kind == "result":
            self._on_result(run, event.get("result") or {})

    def _on_step(self, run: Run, step: dict[str, Any]) -> None:
        kind, state = step.get("step_type"), step.get("state")
        index = int(step.get("step_index") or 0)
        if kind == "checkpoint" and state == "DONE":
            run.compacted = True
        elif kind == "agent_response" and step.get("text_delta"):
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

    async def models(self) -> list[str]:
        if not self._models or time.time() - self._models_at > _MODELS_TTL_S:
            code, output = await self.query("models")
            if code == 0:
                self._models = [line.split("\t")[0].strip() for line in output.splitlines() if "\t" in line]
                self._models_at = time.time()
        return self._models

    async def login_problem(self) -> str:
        code, output = await self.query("models")
        return "" if code == 0 else f"not logged in, run `agy` once on the machine ({output.splitlines()[-1][:120]})"

    def trust_problem(self) -> str:
        """The user trusts the workspace in agy's own settings, which subpilot never edits."""
        settings = Path.home() / SETTINGS
        try:
            trusted = json.loads(settings.read_text()).get("trustedWorkspaces", [])
        except (OSError, ValueError, AttributeError):
            trusted = []
        workspace = str(self.paths.workspace)
        return "" if workspace in trusted else f'add "{workspace}" to the "trustedWorkspaces" list of ~/{SETTINGS}'

    async def usage(self, reported: Any) -> str:
        code, output = await self.query("usage", "--json")
        try:
            groups = _find_groups(json.loads(output)) if code == 0 else []
        except ValueError:
            groups = []
        lines = []
        for group in groups:
            buckets = [f"{bucket.get('window')} {100 * float(bucket.get('remaining_fraction') or 0):.0f}% left"
                       for bucket in group.get("buckets") or ()]
            lines.append(f"{group.get('name')}: {', '.join(buckets)}")
        return "\n".join(lines)


def _find_groups(data: Any) -> list[dict[str, Any]]:
    """The quota groups, wherever this version of agy nests them."""
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("groups"), list):
        return list(data["groups"])
    return next((groups for value in data.values() if (groups := _find_groups(value))), [])
