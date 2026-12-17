"""Checks of the installation, for `subpilot doctor` and /doctor."""

import asyncio

from . import voice
from .backends import Backend
from .config import Config
from .ipc import request
from .paths import Paths


async def report(config: Config, paths: Paths, backends: dict[str, Backend]) -> list[str]:
    """One line per check, starting with ✓, ⚠️ or ✗."""
    lines = [await _daemon_line(paths), _permissions_line(paths)]
    if (paths.workspace / "CLAUDE.md").exists():
        lines.append("✗ workspace/CLAUDE.md exists: Claude reads it instead of AGENTS.md, delete it")
    for backend in backends.values():
        lines += await _backend_lines(backend)
    if config.voice.replies != "off" and not voice.can_speak():
        lines.append("✗ voice replies are on, but the `tts` extra is not installed")
    lines.append("✓ voice notes are transcribed here" if voice.can_transcribe() else
                 "⚠️ voice notes are not transcribed (`stt` extra not installed): agents get the audio file")
    if config.webhook.enabled:
        lines.append(f"✓ webhook on http://127.0.0.1:{config.webhook.port}/webhook/<name>")
    return lines


async def _daemon_line(paths: Paths) -> str:
    try:
        await asyncio.to_thread(request, paths.socket, {"op": "ping"}, 5)
    except (OSError, ValueError):
        return "✗ the daemon is not running"
    return "✓ the daemon is running"


def _permissions_line(paths: Paths) -> str:
    if not paths.env.exists():
        return f"✗ {paths.env} is missing: run `subpilot setup`"
    if paths.env.stat().st_mode & 0o077:
        return f"✗ {paths.env} can be read by other users: chmod 600 it"
    return "✓ secrets are private"


async def _backend_lines(backend: Backend) -> list[str]:
    name = f"{backend.mark} {backend.label}"
    if backend.find_binary() is None:
        return [f"⚠️ {name}: not installed (or disable it in config.yaml: backends.{backend.name}.enabled)"]
    version = await backend.version()
    if not version:
        return [f"✗ {name}: `{backend.name} --version` failed"]
    problem = await backend.login_problem()
    return [f"✗ {name} {version}: {problem}" if problem else f"✓ {name} {version}, logged in"]
