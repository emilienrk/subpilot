"""One execution of a CLI: start it, read its JSON events, pause or stop it, and keep what it said and did."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .process import signal_group, stop_group, wait_exit
from .usage import Context

if TYPE_CHECKING:
    from .backends.base import Backend

logger = logging.getLogger(__name__)

# Quiet time after the result before the turn is over: a child left behind may hold stdout open for hours.
GRACE_S = 3.0
_MAX_LINE = 64 * 1024 * 1024  # an event can carry a whole file
_NOISE_LINES = 40


class Failure(Enum):
    QUOTA = auto()      # the subscription's limit is reached
    LOST = auto()       # the session does not exist any more, or cannot take more
    SATURATED = auto()  # the session is too heavy, compacting it may help
    TRANSIENT = auto()  # worth one retry
    LOGIN = auto()
    OTHER = auto()


@dataclass
class Result:
    ok: bool
    text: str = ""
    error: str = ""


@dataclass
class Run:
    """What is asked of the CLI, then what it reported. Backends fill the second part from its events."""
    id: str
    model: str | None = None
    effort: str | None = None
    session: str | None = None  # resumed, or None for a new one
    fork: bool = False
    on_session: Callable[[str], None] | None = None  # called as soon as the CLI gives its session id
    on_ready: Callable[[], None] | None = None  # called once the CLI has its prompt

    prompt: str = ""
    session_id: str | None = None
    texts: dict[int, str] = field(default_factory=dict)  # step number -> text
    step: int = 0
    actions: list[str] = field(default_factory=list)
    open_tools: dict[str, str] = field(default_factory=dict)  # call id -> description
    result: Result | None = None
    settled: bool = False  # the result is in, and nothing says that more is coming
    usage: Any = None
    context: Context = field(default_factory=Context)
    compacted: bool = False  # the CLI summarized its session
    noise: list[str] = field(default_factory=list)

    pause_requested: bool = False  # pause between two actions, to hand over a new message
    at_boundary: bool = False  # an action just ended, none is running
    paused: bool = False
    stopped: bool = False
    timed_out: bool = False
    started: float = field(default_factory=time.time)
    process: asyncio.subprocess.Process | None = None
    _input: asyncio.StreamWriter | None = None

    def finish(self, ok: bool, text: str = "", error: str = "") -> None:
        if ok and self.compacted and not text.strip():
            text = "Conversation compacted."
        self.result = Result(ok, text.strip(), error.strip())
        self.settled = True

    def add_text(self, text: str) -> None:
        self.texts[self.step] = self.texts.get(self.step, "") + text

    def tool_started(self, call: str, description: str) -> None:
        self.open_tools[call] = description

    def tool_ended(self, call: str, ok: bool, description: str = "") -> None:
        description = self.open_tools.pop(call, "") or description
        self.actions.append(f"{'✓' if ok else '✗'} {description}")
        self.at_boundary = not self.open_tools

    @property
    def said(self) -> str:
        """Everything the agent wrote, for a turn paused before its result."""
        return "\n\n".join(text.strip() for _, text in sorted(self.texts.items()) if text.strip())

    @property
    def ok(self) -> bool:
        return self.result is not None and self.result.ok

    @property
    def error(self) -> str:
        if self.result is not None:
            return self.result.error
        return "\n".join(self.noise) or "it exited without an answer"

    @property
    def takes_input(self) -> bool:
        return self._input is not None and not self.stopped

    async def send(self, line: str) -> bool:
        """Give a live CLI another message. False when it does not take input any more."""
        if self._input is None or self.stopped:
            return False
        try:
            self._input.write(line.encode())
            await self._input.drain()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True

    async def stop(self) -> None:
        self.stopped = True
        if self.process is not None:
            await stop_group(self.process)

    def close_input(self) -> None:
        if self._input is not None:
            self._input.close()
            self._input = None


async def execute(run: Run, backend: "Backend", prompt: str, cwd: Path, env: dict[str, str], deadline: float) -> None:
    """Run the CLI until its result, a pause, a stop or the deadline (epoch seconds)."""
    if run.stopped:
        return
    run.prompt = prompt
    binary = backend.find_binary()
    if binary is None:
        run.finish(False, error=f"{backend.name} is not installed, or not on the service's PATH")
        return
    arguments, stdin = await backend.command(run, prompt)
    process = run.process = await asyncio.create_subprocess_exec(
        binary, *arguments, cwd=cwd, env=backend.environment({**env, "SUBPILOT_RUN": run.id}),
        stdin=asyncio.subprocess.DEVNULL if stdin is None else asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, limit=_MAX_LINE, start_new_session=True)
    try:
        if run.stopped:  # while the process was starting
            signal_group(process, signal.SIGTERM)
        if stdin is not None:
            run._input = process.stdin
            await run.send(stdin)  # a process that died early says why in its output
            if not backend.live_input:
                run.close_input()
        if run.on_ready:
            run.on_ready()
        await _read_events(run, backend, process, deadline)
        run.close_input()
        await _end(run, process)
    except BaseException:
        signal_group(process, signal.SIGKILL)  # the agent must not outlive its turn
        raise
    finally:
        run.close_input()
        # asyncio has no public way to close a pipe that a child left behind still holds.
        process._transport.close()  # type: ignore[attr-defined]


async def _read_events(run: Run, backend: "Backend", process: asyncio.subprocess.Process, deadline: float) -> None:
    assert process.stdout is not None
    while True:
        remaining = max(0.0, deadline - time.time())
        patience = min(GRACE_S, remaining) if run.settled else remaining
        try:
            async with asyncio.timeout(patience):
                raw = await process.stdout.readline()
        except TimeoutError:
            run.timed_out = not run.settled
            return
        except ValueError:  # a line over _MAX_LINE
            logger.warning("%s: an event was too long and was skipped", backend.name)
            continue
        if not raw:
            return
        _handle_line(run, backend, raw.decode(errors="replace").strip())
        if run.settled:
            run.close_input()  # a live CLI exits once its input ends
        if run.at_boundary:
            run.at_boundary = False
            if run.pause_requested and not run.settled and not run.stopped:
                run.paused = True
                return


def _handle_line(run: Run, backend: "Backend", line: str) -> None:
    try:
        event = json.loads(line)
    except ValueError:
        event = None
    if isinstance(event, dict):
        known = run.session_id
        backend.on_event(run, event)
        if run.session_id and run.session_id != known and run.on_session:
            run.on_session(run.session_id)
    elif line:
        run.noise = [*run.noise, line][-_NOISE_LINES:]


async def _end(run: Run, process: asyncio.subprocess.Process) -> None:
    if run.paused or run.stopped or run.timed_out:
        await stop_group(process)
    elif not await wait_exit(process, GRACE_S):
        # Only the CLI itself: what it left running on purpose (a server, for example) stays.
        with contextlib.suppress(ProcessLookupError):
            os.kill(process.pid, signal.SIGTERM)
        if not await wait_exit(process, GRACE_S):
            signal_group(process, signal.SIGKILL)
