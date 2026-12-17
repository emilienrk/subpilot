"""history.jsonl: every exchange with every agent, full text, one JSON object per line."""

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from .files import write_atomic

CONTEXT_CHARS = 48_000


@dataclass
class Exchange:
    at: float
    kind: str  # chat, btw, task or webhook
    topic: int
    backend: str
    user: str
    answer: str
    conversation_id: str = ""


class History:
    def __init__(self, path: Path) -> None:
        self._path = path

    def append(self, exchange: Exchange) -> None:
        self._path.touch(mode=0o600)
        with self._path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(asdict(exchange), ensure_ascii=False) + "\n")

    def _all(self) -> Iterator[Exchange]:
        try:
            file = self._path.open("rb")
        except FileNotFoundError:
            return
        with file:
            for line in file:
                try:
                    yield Exchange(**json.loads(line))
                except (ValueError, TypeError):
                    continue

    def conversation(self, identifier: str) -> list[Exchange]:
        return [e for e in self._all() if e.kind == "chat" and e.conversation_id == identifier]

    def context(self, identifier: str, resumed: str | None = None) -> str:
        exchanges = self.conversation(identifier)
        unseen = missed_by(resumed, exchanges) if resumed else exchanges
        size = 0
        for index, exchange in enumerate(reversed(unseen)):
            size += len(as_text([exchange])) + (2 if index else 0)
            if size > CONTEXT_CHARS:
                path = self._path.parent / "conversations" / f"{identifier}.txt"
                write_atomic(path, as_text(exchanges), 0o600)
                latest = as_text(unseen[-index:]) if index else ""
                return f"The beginning is omitted here. The whole conversation is in {path}\n\n{latest}".strip()
        return as_text(unseen)

    def said_since(self, since: float) -> list[Exchange]:
        """What the user and the agents said to each other, scheduled tasks and webhooks excluded."""
        return [e for e in self._all() if e.kind in ("chat", "btw") and e.at > since]


def missed_by(backend: str, exchanges: list[Exchange]) -> list[Exchange]:
    """The exchanges that other agents had since `backend` last spoke."""
    last = max((index for index, e in enumerate(exchanges) if e.backend == backend), default=-1)
    return exchanges[last + 1:]


def as_text(exchanges: list[Exchange], chars: int | None = None) -> str:
    return "\n\n".join(f"User: {_cut(e.user, chars)}\n{e.backend}: {_cut(e.answer, chars)}" for e in exchanges)


def _cut(text: str, chars: int | None) -> str:
    return text if chars is None or len(text) <= chars else text[:chars] + " […]"
