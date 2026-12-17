"""Where subpilot keeps its files, all under SUBPILOT_HOME (default ~/.subpilot)."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    home: Path

    @classmethod
    def default(cls) -> "Paths":
        return cls(Path(os.environ.get("SUBPILOT_HOME") or Path.home() / ".subpilot").expanduser().resolve())

    @property
    def config(self) -> Path:
        return self.home / "config.yaml"

    @property
    def env(self) -> Path:
        return self.home / ".env"

    @property
    def state(self) -> Path:
        return self.home / "state.json"

    @property
    def tasks(self) -> Path:
        return self.home / "tasks.json"

    @property
    def history(self) -> Path:
        return self.home / "history.jsonl"

    @property
    def socket(self) -> Path:
        return self.home / "daemon.sock"

    @property
    def lock(self) -> Path:
        return self.home / "daemon.lock"

    @property
    def conversations(self) -> Path:
        return self.home / "conversations"

    @property
    def data(self) -> tuple[Path, ...]:
        """Everything that subpilot writes in its home, its code excepted."""
        return (self.config, self.env, self.state, self.tasks, self.history, self.socket, self.lock, self.conversations,
                self.workspace)

    @property
    def workspace(self) -> Path:
        return self.home / "workspace"

    @property
    def skills(self) -> Path:
        return self.workspace / "skills"

    @property
    def inbox(self) -> Path:
        return self.workspace / "inbox"

    @property
    def out(self) -> Path:
        return self.workspace / "out"
