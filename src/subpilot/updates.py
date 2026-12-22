"""Updates of the agents' CLIs, checked with one real message, and of subpilot itself."""

import asyncio
import contextlib
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from . import prompts
from .backends import Backend
from .engine import Engine
from .process import capture
from .state import State
from .telegram import Telegram, TelegramError

SERVICE = "subpilot.service"
_UPDATE_TIMEOUT_S = 900
_AGENT_TIMEOUT_S = 300  # a CLI may wait for an answer that nobody can give
_IDLE_CHECK_S = 5.0
_SOURCE = Path(__file__).resolve().parents[2]
# The new version loads and accepts the configuration.
_CHECK = "from subpilot import cli, config, paths; config.load(paths.Paths.default())"


class Updates:
    def __init__(self, engine: Engine, telegram: Telegram, state: State) -> None:
        self._engine = engine
        self._telegram = telegram
        self._state = state
        self._updating = False

    async def nightly(self) -> None:
        """Silent unless something fails."""
        failures = [line for line in await self.update_agents() if line.startswith("❌")]
        if failures:
            await self._telegram.send(0, "\n".join(failures))

    async def update_agents(self, progress: Callable[[list[str]], Awaitable[None]] | None = None) -> list[str]:
        """One line per installed agent; a failure starts with ❌. `progress` gets the lines before each agent."""
        lines: list[str] = []
        for backend in self._engine.backends.values():
            if backend.find_binary() is None:
                continue
            while self._engine.busy:  # never replace a CLI that is working
                await asyncio.sleep(_IDLE_CHECK_S)
            if progress:
                await progress([*lines, f"⏳ {backend.label}…"])
            lines.append(await self._update(backend))
        return lines

    async def _update(self, backend: Backend) -> str:
        if problem := await backend.version_problem():
            return f"⚠️ {backend.label}: {problem}"
        before = await backend.version()
        code, output = await backend.query(*backend.update_command, timeout=_AGENT_TIMEOUT_S)
        after = await backend.version()
        if code != 0:
            return f"❌ {backend.label}: update failed: {output[-300:]}"
        if after == before:
            return f"✓ {backend.label} {after}: up to date"
        try:
            async with asyncio.timeout(_AGENT_TIMEOUT_S):
                turn = (await self._engine.background(prompts.SMOKE_TEST, "check", "[update check]", backend.name)).turn
        except TimeoutError:
            return f"❌ {backend.label} {before} → {after}: updated, but it does not answer"
        if turn.ok and "OK" in turn.text.upper():
            return f"✓ {backend.label} {before} → {after}: works"
        problem = turn.text if turn.ok else turn.run.error
        return f"❌ {backend.label} {before} → {after}: updated, but its test failed: {problem[-300:]}"

    async def update_everything(self) -> None:
        """/update: the agents, then subpilot, which restarts when it changed. One message shows the progress."""
        if self._updating:
            await self._telegram.send(0, "An update is already running.")
            return
        self._updating = True
        try:
            message_id = (await self._telegram.send(0, "⏳ Updating, once nothing runs…"))[-1]

            async def show(lines: list[str]) -> None:
                with contextlib.suppress(TelegramError):
                    await self._telegram.edit(message_id, "\n".join(lines))

            lines = await self.update_agents(show)
            await show([*lines, "⏳ subpilot…"])
            line, changed = await self._update_subpilot()
            await show([*lines, line])
            if changed:
                await self._restart()
        finally:
            self._updating = False

    async def _update_subpilot(self) -> tuple[str, bool]:
        """(line for the user, whether a restart is needed). From a git checkout, or from `uv tool install`."""
        uv = shutil.which("uv") or "uv"
        if not (_SOURCE / ".git").exists():
            code, output = await capture([uv, "tool", "upgrade", "subpilot"], timeout=_UPDATE_TIMEOUT_S)
            changed = code == 0 and "Updated" in output
        else:
            code, output, changed = await self._update_checkout(uv)
        if code != 0:
            return f"❌ subpilot: update failed, still on the previous version: {output[-300:]}", False
        return ("✓ subpilot: updated" if changed else "✓ subpilot: up to date"), changed

    async def _update_checkout(self, uv: str) -> tuple[int, str, bool]:
        """(exit code, output, whether the version changed). Goes back when the new version does not start."""
        git = ["git", "-C", str(_SOURCE)]
        # --inexact keeps the optional extras.
        sync = [uv, "sync", "--inexact", "--no-dev", "--project", str(_SOURCE)]
        _, before = await capture([*git, "rev-parse", "HEAD"])
        code, output = await capture([*git, "pull", "--ff-only"], timeout=_UPDATE_TIMEOUT_S)
        _, after = await capture([*git, "rev-parse", "HEAD"])
        if code != 0 or before == after:
            return code, output, False
        for step in (sync, [sys.executable, "-c", _CHECK]):
            code, output = await capture(step, timeout=_UPDATE_TIMEOUT_S)
            if code != 0:
                await capture([*git, "reset", "--keep", before])
                await capture(sync, timeout=_UPDATE_TIMEOUT_S)
                return code, output, False
        return 0, output, True

    async def _restart(self) -> None:
        if "INVOCATION_ID" not in os.environ:  # set by systemd
            await self._telegram.send(0, "Restart subpilot to use the new version.")
            return
        while self._engine.busy or self._engine.scripts:
            await asyncio.sleep(_IDLE_CHECK_S)
        self._state.restart_notice = "✅ subpilot restarted on its new version."
        self._state.save()
        await capture(["systemctl", "--user", "--no-block", "restart", SERVICE])
