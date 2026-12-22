"""The daemon's persistent state: choices made in Telegram, conversations and their agent sessions.

A conversation belongs to one Telegram topic (0 outside topics) and holds one CLI session per agent."""

import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .files import read_json, write_json
from .memory import Change
from .usage import Context

PAST_CONVERSATIONS = 10
_SHOWN_TURNS = 200


@dataclass
class Answer:
    topic: int
    texts: list[str]
    files: list[str]
    reply_to: int | None
    speech: str
    audio: str = ""
    hint: str = ""
    turn: str = ""  # the chat turn it answers
    silent: bool = False  # the phone does not ring
    rich: bool = False
    id: str = field(default_factory=lambda: secrets.token_hex(8))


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
    typed: bool = False
    conversation_id: str = ""
    album: list[int] = field(default_factory=list)  # the ids of its other messages

    @property
    def ids(self) -> list[int]:
        return [*([self.message_id] if self.message_id else []), *self.album]


@dataclass
class Shown:
    """The messages of one chat turn in Telegram, both sides, for /undo."""
    conversation_id: str
    messages: list[int] = field(default_factory=list)


@dataclass
class Notice:
    text: str
    messages: list[Message]


@dataclass
class Session:
    """A CLI's own conversation. `seen` holds the digests of the memory files it last saw."""
    id: str
    seen: dict[str, str] = field(default_factory=dict)
    context: Context = field(default_factory=Context)


@dataclass
class Conversation:
    id: str = field(default_factory=lambda: secrets.token_hex(8))
    started: float = field(default_factory=time.time)
    title: str = ""
    sessions: dict[str, Session] = field(default_factory=dict)
    last_messages: list[Message] = field(default_factory=list)
    last_activity: float = 0
    reviewed_through: int = 0
    reviewed_on: str = ""
    review_failures: int = 0
    review_after: float = 0  # no new attempt before, after a failure

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Conversation":
        sessions = {name: Session(session["id"], session.get("seen", {}), Context(**session.get("context", {})))
                    for name, session in data["sessions"].items()}
        messages = [Message(**message) for message in data["last_messages"]]
        return cls(**{**data, "sessions": sessions, "last_messages": messages})


@dataclass
class Topic:
    current: Conversation = field(default_factory=Conversation)
    past: list[Conversation] = field(default_factory=list)
    unnamed: bool = False  # the user gave it no name: the next answer does

    def conversation(self, identifier: str) -> Conversation:
        for conversation in (self.current, *self.past):
            if conversation.id == identifier:
                return conversation
        raise ValueError("This conversation is no longer available.")

    def start_conversation(self) -> Conversation:
        if self.current.title:
            self.past = [self.current, *self.past][:PAST_CONVERSATIONS]
        self.current = Conversation()
        return self.current

    def resume(self, conversation: Conversation) -> None:
        self.past.remove(conversation)
        self.start_conversation()
        self.current = conversation

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Topic":
        return cls(Conversation.from_dict(data["current"]), [Conversation.from_dict(past) for past in data["past"]],
                   data.get("unnamed", False))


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
        self.incoming: list[dict[str, Any]] = data.get("incoming", [])
        self.outbox = [Answer(**answer) for answer in data.get("outbox", [])]
        self.shown = {turn: Shown(**shown) for turn, shown in data.get("shown", {}).items()}
        self.keyboards: list[int] = data.get("keyboards", [])  # messages whose buttons are still shown
        self.update_offset: int = data.get("update_offset", 0)
        self.memory_changes = [Change(**change) for change in data.get("memory_changes", [])]
        self.usage: dict[str, Any] = data.get("usage", {})  # per agent, as its CLI last reported it
        self.init_suggested: bool = data.get("init_suggested", False)
        self.restart_notice: str = data.get("restart_notice", "")  # sent once, at the next start
        self.notices = [Notice(item["text"], [Message(**m) for m in item["messages"]])
                        for item in data.get("notices", [])]
        self.interrupted = [Message(**message) for message in data.get("interrupted", [])]

    def save(self) -> None:
        data = {key: value for key, value in vars(self).items() if not key.startswith("_")}
        data["topics"] = {str(key): asdict(topic) for key, topic in self.topics.items()}
        data["memory_changes"] = [asdict(change) for change in self.memory_changes]
        data["pending"] = [asdict(message) for message in self.pending]
        data["outbox"] = [asdict(answer) for answer in self.outbox]
        data["shown"] = {turn: asdict(shown) for turn, shown in self.shown.items()}
        data["notices"] = [asdict(notice) for notice in self.notices]
        data["interrupted"] = [asdict(message) for message in self.interrupted]
        write_json(self._path, data)

    def received(self, message_id: int | None) -> None:
        """Remove an incoming message or album in the same save that queues it."""
        album = next((raw.get("media_group_id") for raw in self.incoming if raw["message_id"] == message_id), None)
        self.incoming = [raw for raw in self.incoming if raw["message_id"] != message_id
                         and (album is None or raw.get("media_group_id") != album)]

    def begin_turn(self, turn: str, conversation_id: str) -> None:
        self.shown[turn] = Shown(conversation_id)
        self.shown = dict(list(self.shown.items())[-_SHOWN_TURNS:])

    def track(self, turn: str, message_ids: list[int]) -> None:
        """Remember the Telegram messages of a chat turn. Those of any other turn are ignored."""
        if turn in self.shown:
            self.shown[turn].messages += message_ids

    def topic(self, number: int) -> Topic:
        return self.topics.setdefault(number, Topic())

    def model_for(self, backend: str) -> str | None:
        return self.models.get(backend) or self._config.backends[backend].model

    @property
    def effort(self) -> str | None:
        return self.effort_choice or self._config.effort

    @property
    def verbose(self) -> bool:
        return self._config.verbose if self.verbose_choice is None else self.verbose_choice
