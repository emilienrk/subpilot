"""Scheduled tasks: catch up missed runs, but never replay an interrupted run automatically."""

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import cron
from .files import read_json, write_json

logger = logging.getLogger(__name__)

_MAX_SLEEP_S = 30.0  # the clock may jump (suspend, NTP)


@dataclass
class Task:
    id: str
    name: str
    schedule: str
    prompt: str
    next_run: float | None  # epoch seconds, None while paused
    backend: str | None = None  # None: the one active at each run
    topic: int = 0
    builtin: bool = False
    last_started: float = 0
    last_agent: str = ""
    last_result: str = ""
    delivery: str = ""
    command: str = ""  # a shell command to run instead of waking an agent with `prompt`
    ring: bool | None = None  # None: see `rings`

    @property
    def rings(self) -> bool:
        """The phone rings when it succeeds. It always does for a failure."""
        return self.ring if self.ring is not None else self.once or bool(self.command)

    @property
    def once(self) -> bool:
        return _date(self.schedule) is not None


def next_time(schedule: str, tz: ZoneInfo, after: float) -> float:
    """When a cron expression or a one-off local date comes next. Raises ValueError."""
    date = _date(schedule)
    if date is None:
        return cron.parse(schedule).next_after(datetime.fromtimestamp(after, UTC), tz).timestamp()
    moment = (date if date.tzinfo else date.replace(tzinfo=tz)).timestamp()
    if moment <= after:
        raise ValueError(f"{schedule} is in the past")
    return moment


def _date(schedule: str) -> datetime | None:
    try:
        return datetime.fromisoformat(schedule.strip())
    except ValueError:
        return None


class Scheduler:
    def __init__(self, path: Path, tz: ZoneInfo, run: Callable[[Task], Awaitable[None]],
                 interrupted: Callable[[Task], Awaitable[None]]) -> None:
        self._path = path
        self._tz = tz
        self._run = run
        self._interrupted = interrupted
        self.tasks = [Task(**task) for task in read_json(path, [])]
        self._running: dict[str, asyncio.Task[None]] = {}
        self._changed = asyncio.Event()

    def add(self, name: str, schedule: str, prompt: str = "", backend: str | None = None, topic: int = 0,
            command: str = "", ring: bool | None = None) -> Task:
        """Raises ValueError when something is missing or the schedule is wrong."""
        prompt, command = prompt.strip(), command.strip()
        if not name.strip() or bool(prompt) == bool(command):
            raise ValueError("a task needs a name, and either a prompt or a command")
        task = Task(secrets.token_hex(3), name.strip(), schedule.strip(), prompt,
                    next_time(schedule, self._tz, time.time()), backend, topic, command=command, ring=ring)
        self.tasks.append(task)
        self._save()
        return task

    def update(self, task: Task, schedule: str = "", prompt: str = "", command: str = "",
               ring: bool | None = None) -> None:
        """Change what is given. A prompt replaces a command, and the reverse. Raises ValueError."""
        schedule, prompt, command = schedule.strip(), prompt.strip(), command.strip()
        if task.builtin:
            raise ValueError(f"{task.name} is built in: change it in config.yaml")
        if (prompt and command) or not (schedule or prompt or command or ring is not None):
            raise ValueError("give a new schedule or ring, or either a prompt or a command")
        if schedule:
            next_run = next_time(schedule, self._tz, time.time())
            task.schedule = schedule
            task.next_run = None if task.next_run is None else next_run
        if prompt or command:
            task.prompt, task.command = prompt, command
        if ring is not None:
            task.ring = ring
        self._save()

    def set_builtin(self, identifier: str, name: str, schedule: str, enabled: bool) -> None:
        """Create, update or remove a built-in task to match the configuration."""
        known = self.find(identifier)
        if known is not None and (not enabled or known.schedule != schedule):
            self.tasks.remove(known)
            known = None
        if known is None and enabled:
            next_run = next_time(schedule, self._tz, time.time())
            self.tasks.append(Task(identifier, name, schedule, "(built in)", next_run, builtin=True))
        self._save()

    def find(self, identifier: str) -> Task | None:
        return next((task for task in self.tasks if task.id == identifier), None)

    def get(self, identifier: str) -> Task:
        task = self.find(identifier)
        if task is None:
            raise ValueError(f"there is no task {identifier!r}")
        return task

    def pause(self, task: Task) -> None:
        task.next_run = None
        self._save()

    def resume(self, task: Task) -> None:
        task.next_run = next_time(task.schedule, self._tz, time.time())
        self._save()

    def delete(self, task: Task) -> None:
        if task.builtin:
            raise ValueError(f"{task.name} is built in: pause it, or disable it in config.yaml")
        if task in self.tasks:
            self.tasks.remove(task)
            self._save()

    def set_backend(self, task: Task, backend: str | None) -> None:
        task.backend = backend
        self._save()

    def start(self, task: Task) -> bool:
        """Run a task now. False when it is already running."""
        if task.id in self._running:
            return False
        self._running[task.id] = asyncio.create_task(self._run_logged(task))
        return True

    async def loop(self) -> None:
        async with asyncio.TaskGroup() as notices:
            for task in self.tasks:
                if task.last_result == "running":
                    self._advance(task)
                    notices.create_task(self._notify(task))
            await self._schedule()

    async def _notify(self, task: Task) -> None:
        started = task.last_started
        await self._interrupted(task)
        if task.last_started == started:
            task.last_result = "interrupted"
            self._save()

    async def _schedule(self) -> None:
        while True:
            now = time.time()
            for task in [task for task in self.tasks if task.next_run is not None and task.next_run <= now]:
                self.start(task)
            upcoming = min((task.next_run for task in self.tasks
                            if task.next_run is not None and task.id not in self._running), default=now + _MAX_SLEEP_S)
            self._changed.clear()
            try:
                # Not wait_for: before Python 3.12 it can swallow the cancellation that stops the daemon.
                async with asyncio.timeout(min(_MAX_SLEEP_S, max(0.05, upcoming - time.time()))):
                    await self._changed.wait()
            except TimeoutError:
                continue

    def begin(self, task: Task, agent: str) -> None:
        task.last_started = time.time()
        task.last_agent = agent
        task.last_result = "running"
        task.delivery = ""
        self._save()

    async def _run_logged(self, task: Task) -> None:
        try:
            await self._run(task)
        except Exception:
            task.last_result = "failed"
            logger.exception("task %s failed", task.name)
        finally:
            del self._running[task.id]
        if task.once and (task.next_run is None or task.next_run <= time.time()):
            self.delete(task)
        else:
            self._advance(task)
            self._save()

    def _advance(self, task: Task) -> None:
        if task.next_run is not None and task.next_run <= time.time():
            task.next_run = None if task.once else next_time(task.schedule, self._tz, time.time())

    async def shutdown(self) -> None:
        for running in list(self._running.values()):
            running.cancel()
        await asyncio.gather(*self._running.values(), return_exceptions=True)

    def _save(self) -> None:
        write_json(self._path, [asdict(task) for task in self.tasks])
        self._changed.set()
