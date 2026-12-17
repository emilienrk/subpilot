"""history.jsonl: every exchange with every agent, full text, one JSON object per line."""

import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

RECENT_EXCHANGES = 6
RECENT_CHARS = 2000  # per message, in the block given to an agent
_TAIL_BYTES = 4_000_000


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

    def _tail(self) -> Iterator[Exchange]:
        """The latest exchanges, oldest first. Only the end of the file is read."""
        try:
            file = self._path.open("rb")
        except OSError:
            return
        with file:
            start = max(0, file.seek(0, 2) - _TAIL_BYTES)
            file.seek(start)
            if start:
                file.readline()
            for line in file:
                try:
                    yield Exchange(**json.loads(line))
                except (ValueError, TypeError):
                    continue

    def conversation(self, identifier: str) -> list[Exchange]:
        return [e for e in self._tail() if e.kind == "chat" and e.conversation_id == identifier]

    def said_since(self, since: float) -> list[Exchange]:
        """What the user and the agents said to each other, scheduled tasks and webhooks excluded."""
        return [e for e in self._tail() if e.kind in ("chat", "btw") and e.at > since]


def missed_by(backend: str, exchanges: list[Exchange]) -> list[Exchange]:
    """The exchanges that other agents had since `backend` last spoke."""
    last = max((index for index, e in enumerate(exchanges) if e.backend == backend), default=-1)
    return exchanges[last + 1:]


def as_text(exchanges: list[Exchange], chars: int = RECENT_CHARS) -> str:
    return "\n\n".join(f"User: {_cut(e.user, chars)}\n{e.backend}: {_cut(e.answer, chars)}" for e in exchanges)


def _cut(text: str, chars: int) -> str:
    return text if len(text) <= chars else text[:chars] + " […]"
