"""Child processes: a clean environment, process groups, and short commands whose output is captured."""

import asyncio
import contextlib
import os
import re
import signal
from pathlib import Path

from .config import Config

_HIDDEN = re.compile(r"TELEGRAM_.*|ANTHROPIC_.*|CLAUDECODE|WEBHOOK_SECRET|.*_API_KEY")
ANSI = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")
KILL_DELAY_S = 5.0


def agent_environment(config: Config) -> dict[str, str]:
    """The daemon's environment without secrets, plus what `env_passthrough` allows (from .env first)."""
    env = {key: value for key, value in os.environ.items() if not _HIDDEN.fullmatch(key)}
    for name in config.env_passthrough:
        value = config.secrets.get(name) or os.environ.get(name)
        if value:
            env[name] = value
    return env


def signal_group(process: asyncio.subprocess.Process, number: int) -> None:
    """Signal the process and its children: each CLI leads its own process group."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, number)


async def wait_exit(process: asyncio.subprocess.Process, timeout: float) -> bool:
    """True once the process has exited.

    Process.wait() is avoided: on some Python versions it also waits for children that still hold stdout."""
    deadline = asyncio.get_running_loop().time() + timeout
    while process.returncode is None:
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


async def stop_group(process: asyncio.subprocess.Process) -> None:
    """SIGTERM, then SIGKILL after a delay."""
    signal_group(process, signal.SIGTERM)
    if not await wait_exit(process, KILL_DELAY_S):
        signal_group(process, signal.SIGKILL)
        await wait_exit(process, KILL_DELAY_S)


async def capture(command: list[str], env: dict[str, str] | None = None, cwd: Path | None = None,
                  timeout: float = 60, stdin: str = "") -> tuple[int, str]:
    """(exit code, output with stderr) of a short command. A missing binary or a timeout is an error code."""
    code, output, _ = await capture_both(command, env, cwd, timeout, stdin, asyncio.subprocess.STDOUT)
    return code, output


async def capture_both(command: list[str], env: dict[str, str] | None = None, cwd: Path | None = None,
                       timeout: float = 60, stdin: str = "",
                       stderr: int = asyncio.subprocess.PIPE) -> tuple[int, str, str]:
    """Like capture, with stderr apart: (exit code, stdout, stderr)."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command, env=env, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=stderr, start_new_session=True)
    except OSError as error:
        return 127, str(error), ""
    try:
        async with asyncio.timeout(timeout):
            output, errors = await process.communicate(stdin.encode())
    except TimeoutError:
        await stop_group(process)
        return 124, f"no answer in {timeout:.0f} s", ""
    except asyncio.CancelledError:
        await stop_group(process)
        raise
    texts = [data.decode(errors="replace").strip() for data in (output, errors or b"")]
    return process.returncode or 0, texts[0], texts[1]
