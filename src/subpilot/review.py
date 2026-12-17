"""The weekly memory review: an agent reads what was said and updates the shared memory. It can be undone."""

import hashlib
import shutil
import time
from pathlib import Path

from . import prompts
from .buttons import Button, Buttons, Card
from .delivery import SILENT
from .engine import Engine
from .files import write_atomic
from .history import History, as_text
from .paths import Paths
from .state import State
from .workspace import MEMORY_LIMITS

_EXCHANGE_CHARS = 4000


class MemoryReview:
    def __init__(self, paths: Paths, state: State, history: History, engine: Engine, buttons: Buttons) -> None:
        self._paths = paths
        self._state = state
        self._history = history
        self._engine = engine
        self._buttons = buttons

    async def run(self) -> tuple[bool, bool]:
        """Return success and whether a review notice was sent."""
        started = time.time()
        exchanges = self._history.said_since(self._state.last_review)
        if not exchanges:
            return True, False
        source = self._paths.home / "review-exchanges.txt"
        write_atomic(source, as_text(exchanges, _EXCHANGE_CHARS), 0o600)
        self._back_up()
        before = self._digest()
        prompt = prompts.REVIEW.format(exchanges=source, workspace=self._paths.workspace,
                                       user_limit=MEMORY_LIMITS["USER.md"], memory_limit=MEMORY_LIMITS["MEMORY.md"])
        try:
            answer = await self._engine.background(prompt, "review", "[memory review]")
        finally:
            source.unlink(missing_ok=True)
        if answer.turn.ok:
            self._state.last_review = started
            self._state.save()
        changed = self._digest() != before
        if changed:
            await self._report(answer.turn.text)
        if not answer.turn.ok:
            raise RuntimeError("stopped" if answer.turn.stopped else answer.turn.run.error)
        return True, changed

    async def _report(self, summary: str) -> None:
        async def undo() -> Card:
            self._restore()
            return Card("↩️ Memory review undone.")

        async def keep() -> Card:
            return Card(text)

        shown = "I updated your memory files." if summary.strip() in ("", SILENT) else summary.strip()[:1500]
        text = f"🧠 {shown}\n\n(Previous files: {self._paths.review_backup})"
        await self._buttons.send(0, Card(text, [[Button("Undo", undo), Button("OK", keep)]]))

    def _reviewed(self, root: Path) -> list[Path]:
        return [*(root / name for name in MEMORY_LIMITS), root / "skills"]

    def _digest(self) -> str:
        digest = hashlib.sha256()
        for path in self._reviewed(self._paths.workspace):
            for file in [path] if path.is_file() else sorted(path.rglob("*")):
                if file.is_file():
                    digest.update(str(file).encode() + b"\0" + file.read_bytes() + b"\0")
        return digest.hexdigest()

    def _back_up(self) -> None:
        shutil.rmtree(self._paths.review_backup, ignore_errors=True)
        self._paths.review_backup.mkdir(parents=True)
        self._copy(self._paths.workspace, self._paths.review_backup)

    def _restore(self) -> None:
        shutil.rmtree(self._paths.skills)
        self._copy(self._paths.review_backup, self._paths.workspace)

    def _copy(self, source: Path, destination: Path) -> None:
        for path in self._reviewed(source):
            if path.is_dir():
                shutil.copytree(path, destination / path.name, symlinks=True)
            elif path.is_file():
                shutil.copy2(path, destination / path.name)
