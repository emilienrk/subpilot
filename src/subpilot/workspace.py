"""The agents' working directory: shared memory, skills, and the generated AGENTS.md."""

import hashlib
import time
from dataclasses import dataclass

import yaml

from . import agent_files, prompts
from .config import Config
from .files import read_text, write_if_changed
from .paths import Paths

MEMORY_LIMITS = {"SOUL.md": 4000, "USER.md": 2000, "MEMORY.md": 4000}  # characters
INBOX_KEEP_DAYS = 30


@dataclass(frozen=True)
class Skill:
    name: str
    description: str


class Workspace:
    def __init__(self, paths: Paths, config: Config) -> None:
        self.paths = paths
        self._config = config

    def prepare(self) -> None:
        """Write everything the agents read. Called before every turn, so any hand edit is picked up."""
        for directory in (self.paths.workspace, self.paths.skills, self.paths.inbox, self.paths.out):
            directory.mkdir(parents=True, exist_ok=True)
        for name, default in prompts.DEFAULT_MEMORY.items():
            if not (self.paths.workspace / name).exists():
                write_if_changed(self.paths.workspace / name, default)
        write_if_changed(self.paths.workspace / "AGENTS.md", self._instructions())
        agent_files.write(self.paths, self._config)

    def _instructions(self) -> str:
        paths = self.paths
        rules = prompts.RULES.format(
            out=paths.out, projects=self._config.projects, history=paths.history, skills=paths.skills,
            workspace=paths.workspace, user_limit=MEMORY_LIMITS["USER.md"], memory_limit=MEMORY_LIMITS["MEMORY.md"])
        return "\n".join([rules, *(self._memory_block(name) for name in MEMORY_LIMITS)])

    def _memory_block(self, name: str) -> str:
        text = (read_text(self.paths.workspace / name) or "").strip()
        limit = MEMORY_LIMITS[name]
        if len(text) > limit:
            text = f"{text[:limit]}\n[cut here: {name} is over its {limit} characters, shorten it]"
        return f"# {name}\n\n{text}\n"

    def memory_digests(self) -> dict[str, str]:
        return {name: hashlib.sha256((read_text(self.paths.workspace / name) or "").encode()).hexdigest()[:16]
                for name in MEMORY_LIMITS}

    def memory_changes(self, seen: dict[str, str]) -> str:
        """The memory files that differ from what a session last saw, as a block for its next message."""
        changed = [name for name, digest in self.memory_digests().items() if seen.get(name) != digest]
        blocks = "\n".join(self._memory_block(name) for name in changed).strip()
        return prompts.MEMORY_CHANGED.format(files=blocks) if changed else ""

    def memory_is_default(self) -> bool:
        return all(read_text(self.paths.workspace / name) in (None, default)
                   for name, default in prompts.DEFAULT_MEMORY.items())

    def skills(self) -> list[Skill]:
        found = []
        for file in sorted(self.paths.skills.glob("*/SKILL.md")):
            parts = (read_text(file) or "").split("---", 2)
            try:
                header = yaml.safe_load(parts[1]) if len(parts) == 3 and not parts[0].strip() else {}
            except yaml.YAMLError:
                header = {}
            description = header.get("description") if isinstance(header, dict) else None
            found.append(Skill(file.parent.name, " ".join(str(description or "").split())))
        return found

    def clean_inbox(self) -> None:
        limit = time.time() - INBOX_KEEP_DAYS * 86400
        for file in self.paths.inbox.glob("*"):
            if file.is_file() and file.stat().st_mtime < limit:
                file.unlink(missing_ok=True)
