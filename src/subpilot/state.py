"""The daemon's persistent state: choices made in Telegram, conversations and their agent sessions.

A conversation belongs to one Telegram topic (0 outside topics) and holds one CLI session per agent."""

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .files import read_json, write_json

PAST_CONVERSATIONS = 10


@dataclass
class Message:
    """What the user sent: one message, or an album."""
    topic: int = 0
    message_id: int | None = None
    text: str = ""
    files: list[str] = field(default_factory=list)
    voices: list[str] = field(default_factory=list)
    quoted: str = ""
    as_is: bool = False  # a command for the CLI: sent alone, with nothing around it


@dataclass
class Session:
    """A CLI's own conversation. `seen` holds the digests of the memory files it last saw."""
    id: str
    seen: dict[str, str] = field(default_factory=dict)


@dataclass
class Conversation:
    started: float = field(default_factory=time.time)
    title: str = ""
    sessions: dict[str, Session] = field(default_factory=dict)
    # Set by a preset, for this conversation only.
    backend: str | None = None
    model: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Conversation":
        sessions = {name: Session(**session) for name, session in data["sessions"].items()}
        return cls(**{**data, "sessions": sessions})


@dataclass
class Topic:
    current: Conversation = field(default_factory=Conversation)
    past: list[Conversation] = field(default_factory=list)
    last_messages: list[Message] = field(default_factory=list)  # what /retry runs again

    def start_conversation(self) -> Conversation:
        if self.current.title:
            self.past = [self.current, *self.past][:PAST_CONVERSATIONS]
        self.current = Conversation()
        return self.current

    def resume(self, conversation: Conversation) -> None:
        self.start_conversation()
        self.past.remove(conversation)
        self.current = conversation

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Topic":
        return cls(Conversation.from_dict(data["current"]), [Conversation.from_dict(past) for past in data["past"]],
                   [Message(**message) for message in data["last_messages"]])


class State:
    """state.json in memory. Call save() after any change."""

    def __init__(self, path: Path, config: Config) -> None:
        self._path = path
        self._config = config
        data = read_json(path, {})
        self.active_backend: str = data.get("active_backend", "")
        if self.active_backend not in config.enabled_backends:
            self.active_backend = config.default_backend
        self.models: dict[str, str] = data.get("models", {})
        self.effort_choice: str | None = data.get("effort_choice")
        self.verbose_choice: bool | None = data.get("verbose_choice")
        self.topics = {int(key): Topic.from_dict(topic) for key, topic in data.get("topics", {}).items()}
        self.pending = [Message(**message) for message in data.get("pending", [])]  # running or queued
        self.keyboards: list[int] = data.get("keyboards", [])  # messages whose buttons are still shown
        self.update_offset: int = data.get("update_offset", 0)
        self.last_review: float = data.get("last_review", 0.0)
        self.usage: dict[str, Any] = data.get("usage", {})  # per agent, as its CLI last reported it
        self.hooks_seen: dict[str, float] = data.get("hooks_seen", {})  # per agent, last approval request
        self.init_suggested: bool = data.get("init_suggested", False)
        self.restart_notice: str = data.get("restart_notice", "")  # sent once, at the next start

    def save(self) -> None:
        data = {key: value for key, value in vars(self).items() if not key.startswith("_")}
        data["topics"] = {str(key): asdict(topic) for key, topic in self.topics.items()}
        data["pending"] = [asdict(message) for message in self.pending]
        write_json(self._path, data)

    def topic(self, number: int) -> Topic:
        return self.topics.setdefault(number, Topic())

    def backend_for(self, topic: int) -> str:
        chosen = self.topic(topic).current.backend
        return chosen if chosen in self._config.enabled_backends else self.active_backend

    def model_for(self, backend: str, topic: int | None = None) -> str | None:
        if topic is not None and self.topic(topic).current.model and self.backend_for(topic) == backend:
            return self.topic(topic).current.model
        return self.models.get(backend) or self._config.backends[backend].model

    @property
    def effort(self) -> str | None:
        return self.effort_choice or self._config.effort

    @property
    def verbose(self) -> bool:
        return self._config.verbose if self.verbose_choice is None else self.verbose_choice
