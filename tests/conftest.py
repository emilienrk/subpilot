"""The harness: a whole daemon in a temporary home, with fake CLIs and a fake Telegram."""

import asyncio
import contextlib
import json
import os
import sys
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from subpilot import intake, live_view, login, run, turn, updates
from subpilot.config import BACKENDS, load
from subpilot.daemon import Daemon
from subpilot.paths import Paths

from .fake_telegram import TOKEN, USER, FakeTelegram

FAKES = Path(__file__).parent / "fakes"


class Harness:
    def __init__(self, home: Path) -> None:
        self.paths = Paths(home / "subpilot")
        self.fakes = home / "fakes"
        self.telegram = FakeTelegram()
        self.daemon: Daemon
        self._task: asyncio.Task[None] | None = None
        self.paths.home.mkdir()
        self.fakes.mkdir()
        for name in BACKENDS:
            script = self.fakes / name
            script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKES / f"fake_{name}.py"}" "$@"\n')
            script.chmod(0o755)
        self.configure()

    def configure(self, secrets: str = "", **settings: Any) -> None:
        backends = {name: {"path": str(self.fakes / name)} for name in BACKENDS}
        for name, more in settings.pop("backends", {}).items():
            backends[name] |= more
        config = {"timezone": "Europe/Paris", "backends": backends, **settings}
        self.paths.config.write_text(yaml.safe_dump(config))
        self.paths.env.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_ALLOWED_USER_ID={USER}\n{secrets}")
        self.paths.env.chmod(0o600)

    async def start(self) -> None:
        self.daemon = Daemon(self.paths, load(self.paths), self.telegram)
        self.daemon.state.init_suggested = True
        self._task = asyncio.create_task(self.daemon.run())
        await self.until(lambda: self.paths.socket.exists() and self.telegram.sent("setMyCommands"))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def mode(self, agent: str, mode: str) -> None:
        (self.fakes / f"{agent}.mode").write_text(mode)

    def calls(self, agent: str | None = None) -> list[dict[str, Any]]:
        file = self.fakes / "calls.jsonl"
        lines = file.read_text().splitlines() if file.exists() else []
        return [call for call in map(json.loads, lines) if agent in (None, call["agent"])]

    async def until(self, condition: Callable[[], Any], timeout: float = 15) -> Any:
        deadline = asyncio.get_running_loop().time() + timeout
        while not (value := condition()):
            if self._task is not None and self._task.done():
                self._task.result()
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"timed out; the chat shows: {self.telegram.texts()}")
            await asyncio.sleep(0.01)
        return value

    async def shows(self, text: str, topic: int | None = None, timeout: float = 15) -> str:
        """Wait until a message holds this text, and return the message."""
        def find() -> str | None:
            return next((shown for shown in self.telegram.texts(topic) if text in shown), None)
        return str(await self.until(find, timeout))

    async def answers(self, text: str, topic: int | None = None) -> None:
        """Wait until a whole message ends with this text, the questions and cards excepted."""
        await self.until(lambda: any(shown.endswith(text) and not shown.startswith(("❓", "⏰"))
                                     for shown in self.telegram.texts(topic)))

    async def idle(self) -> None:
        await self.until(lambda: not self.daemon.engine.busy and self.daemon.engine._worker.done())  # type: ignore[union-attr]


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Short delays, and an environment whose secrets must not reach the agents."""
    monkeypatch.setattr(run, "GRACE_S", 0.4)
    monkeypatch.setattr(turn, "RETRY_DELAY_S", 0.05)
    monkeypatch.setattr(login, "QUIET_S", 0.1)
    monkeypatch.setattr(intake, "ALBUM_WAIT_S", 0.2)
    monkeypatch.setattr(live_view, "EVERY_S", 0.1)
    monkeypatch.setattr(updates, "_IDLE_CHECK_S", 0.05)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak")
    monkeypatch.setenv("SOME_API_KEY", "leak")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "leak")
    monkeypatch.setenv("CLAUDECODE", "1")


@pytest.fixture
async def bot(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Harness]:
    """Not started, so that a test can configure it first."""
    # A short path: a Unix socket's is limited to 108 characters.
    with tempfile.TemporaryDirectory(prefix="subpilot-", dir=os.environ.get("TMPDIR", "/tmp")) as directory:
        harness = Harness(Path(directory))
        monkeypatch.setenv("FAKE_DIR", str(harness.fakes))
        yield harness
        await harness.stop()
