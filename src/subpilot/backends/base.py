"""What subpilot needs to know about a CLI. One subclass per agent."""

import asyncio
import os
import re
import shutil
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar

from ..config import Config
from ..paths import Paths
from ..process import agent_environment, capture
from ..run import Failure, Run
from ..usage import Context, Window

_PARAMETERS = ("command", "CommandLine", "file_path", "filePath", "AbsolutePath", "TargetFile", "url", "Url", "query",
               "Query", "pattern", "Pattern", "path", "SearchPath", "DirectoryPath", "name", "skill", "description",
               "prompt", "question", "text", "code")
_MODELS_TTL_S = 3600


class Backend(ABC):
    name: ClassVar[str]
    label: ClassVar[str]
    mark: ClassVar[str]
    live_input: ClassVar[bool] = False  # takes messages on stdin while it works; the others are paused and resumed
    can_fork: ClassVar[bool] = False  # a side question can start from a copy of the conversation
    hears_audio: ClassVar[bool] = False
    expands_commands: ClassVar[bool] = False  # runs /commands and /skills itself in unattended mode
    forwarded: ClassVar[tuple[str, ...]] = ()  # the CLI's own commands that are work, not settings
    logins: ClassVar[dict[str, tuple[str, ...]]]  # account -> the CLI's login command, which prints a link
    login_takes_code: ClassVar[bool] = False  # the page gives a code to write on the command's stdin
    installer: ClassVar[str]  # the official install script
    suggestions: ClassVar[dict[str, str]] = {}
    oldest_version: ClassVar[int] = 0  # the first major version that subpilot can drive
    update_command: ClassVar[tuple[str, ...]] = ("update",)
    failures: ClassVar[tuple[tuple[Failure, re.Pattern[str]], ...]]  # the first match wins

    def __init__(self, config: Config, paths: Paths) -> None:
        self.config = config
        self.settings = config.backends[self.name]
        self.paths = paths
        self.last_models: dict[str, str] = {}
        self._models_at = 0.0

    # ── running it ──

    def find_binary(self) -> str | None:
        name = str(Path(self.settings.path).expanduser()) if self.settings.path else self.name
        # First where the official installers put them: an older copy may remain elsewhere.
        official = [str(Path.home() / directory) for directory in (".opencode/bin", ".local/bin")]
        return shutil.which(name, path=os.pathsep.join([*official, os.environ.get("PATH", "")]))

    @abstractmethod
    async def command(self, run: Run, prompt: str) -> tuple[list[str], str | None]:
        """(arguments, what to write on stdin) for this run."""

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        return env

    @abstractmethod
    def on_event(self, run: Run, event: dict[str, Any]) -> None:
        """Record one JSON event of the CLI in the run."""

    def input_line(self, prompt: str) -> str:
        """A message for a CLI with live_input."""
        raise NotImplementedError

    # ── understanding its failures ──

    def classify(self, error: str) -> Failure:
        return next((failure for failure, pattern in self.failures if pattern.search(error)), Failure.OTHER)

    def leaked_reasoning(self, run: Run) -> bool:
        """The answer holds the model's reasoning, and has to be asked for again."""
        return False

    # ── asking it things outside a turn ──

    async def query(self, *arguments: str, timeout: float = 60, stdin: str = "") -> tuple[int, str]:
        binary = self.find_binary()
        if binary is None:
            return 127, "not installed"
        cwd = self.paths.workspace if self.paths.workspace.is_dir() else None
        env = self.environment(agent_environment(self.config))
        return await capture([binary, *arguments], env=env, cwd=cwd, timeout=timeout, stdin=stdin)

    async def start(self, *arguments: str) -> asyncio.subprocess.Process:
        """A command of the CLI to talk with, through pipes."""
        return await asyncio.create_subprocess_exec(
            self.find_binary() or self.name, *arguments, cwd=self.paths.workspace, start_new_session=True,
            env=self.environment(agent_environment(self.config)), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)

    async def version(self) -> str:
        """The version number, or "" when the CLI is missing or broken."""
        code, output = await self.query("--version")
        match = re.search(r"\d+\.\d+[\w.+-]*", output)
        return match[0] if code == 0 and match else ""

    @abstractmethod
    async def login_problem(self) -> str:
        """Why no turn can work, or "" when the CLI is logged in."""

    async def version_problem(self) -> str:
        """Why this version cannot work, or ""."""
        if self.find_binary() is None:
            return "not installed"
        version = await self.version()
        if not version:
            return f"`{self.name} --version` failed"
        if int(version.partition(".")[0]) < self.oldest_version:
            return (f"version {version} is too old, subpilot needs version {self.oldest_version}: "
                    f"`curl -fsSL {self.installer} | bash`")
        return ""

    async def models(self, fresh: bool = False) -> dict[str, str]:
        """The models that the CLI lists now, as name -> label. Asked again every hour, or when `fresh`."""
        if fresh or not self.last_models or time.time() - self._models_at > _MODELS_TTL_S:
            models = await self.list_models()
            if not models:
                self._models_at = 0
                return {}
            self.last_models = models
            self._models_at = time.time()
        return self.last_models

    @abstractmethod
    async def list_models(self) -> dict[str, str]:
        """Ask the CLI. Empty when it gives no list."""

    def model_name(self, name: str) -> str:
        """The model without any separate settings encoded in its CLI id."""
        return name

    def model_choices(self, models: dict[str, str]) -> dict[str, str]:
        return models

    async def knows_model(self, name: str) -> bool:
        """False only when the CLI lists its models and this one is not there."""
        known = await self.models()
        return not known or name.partition("#")[0] in known or name in self.model_choices(known)

    @abstractmethod
    async def usage(self, reported: Any) -> list[Window]:
        """Subscription limits from the CLI, or its last turn for event-only agents."""

    async def context(self, session: str) -> Context | None:
        """Session measurement, when available independently of turn events."""
        return None


def describe(tool: object, parameters: object) -> str:
    """One short line for a tool call: its name and its most telling argument."""
    values = parameters if isinstance(parameters, dict) else {}
    argument = next((values[key] for key in _PARAMETERS if isinstance(values.get(key), str)), "")
    argument = " ".join(argument.replace(str(Path.home()), "~").split())
    return f"{tool or '?'} {argument if len(argument) <= 80 else argument[:79] + '…'}".rstrip()
