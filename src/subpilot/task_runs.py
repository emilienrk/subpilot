"""What happens when a scheduled task runs, and the Telegram cards that show tasks."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from . import prompts
from .buttons import Button, Buttons, Card
from .config import Config
from .delivery import RETRY_S, SILENT, Delivery
from .engine import Engine
from .process import agent_environment, capture_both
from .scheduler import Scheduler, Task
from .state import State
from .telegram import TelegramError

UPDATES = "updates"
_COMMAND_TIMEOUT_S = 600.0
_ERROR_CHARS = 500


class TaskRuns:
    def __init__(self, config: Config, engine: Engine, state: State, buttons: Buttons, delivery: Delivery,
                 nightly: Callable[[], Awaitable[None]], workspace: Path) -> None:
        self._config = config
        self._engine = engine
        self._state = state
        self._buttons = buttons
        self._delivery = delivery
        self._nightly = nightly
        self._workspace = workspace
        self.scheduler: Scheduler  # set by the daemon: each needs the other

    async def interrupted(self, task: Task) -> None:
        text = f"⚠️ Task “{task.name}” was interrupted. Its actions may already have happened."
        while True:
            try:
                await self._buttons.send(task.topic, Card(text, [[self._run_button(task, text, "Run again")]]))
                return
            except TelegramError as error:
                logging.getLogger(__name__).warning("interruption notice failed: %s", error)
                await asyncio.sleep(RETRY_S)

    def _run_button(self, task: Task, text: str, label: str) -> Button:
        async def run_now() -> Card:
            if task not in self.scheduler.tasks:
                return Card("Task no longer exists.")
            started = self.scheduler.start(task)
            return Card(f"{text}\n\n" + ("▶️ Started." if started else "It is already running."))

        return Button(label, run_now)

    async def run(self, task: Task) -> None:
        """Run a task once. The user hears of every failure."""
        try:
            if task.builtin:
                self.scheduler.begin(task, "installed CLIs")
                await self._nightly()
                task.last_result = "check completed"
            elif task.command:
                await self._run_command(task)
            else:
                await self._run_prompt(task)
        except Exception as error:
            text = f"❌ Task “{task.name}” failed: {type(error).__name__}: {error}"
            task.delivery = self._delivery.answer(task.topic, text)
            raise

    async def _run_command(self, task: Task) -> None:
        """No agent: what the command prints is sent as it is, and nothing when it prints nothing."""
        self.scheduler.begin(task, "script")
        script = asyncio.create_task(capture_both(["bash", "-c", task.command], agent_environment(self._config),
                                                  self._workspace, _COMMAND_TIMEOUT_S))
        self._engine.scripts.add(script)
        try:
            code, output, errors = await script
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is None or current.cancelling():  # a shutdown: the next start reports the interruption
                raise
            task.last_result = "stopped"
            task.delivery = self._delivery.answer(task.topic, f"🛑 Task “{task.name}” stopped.")
            return
        finally:
            self._engine.scripts.discard(script)
        task.last_result = "succeeded" if code == 0 else f"failed (exit code {code})"
        if code != 0:
            output = f"❌ Task “{task.name}” {task.last_result}\n{(errors or output)[-_ERROR_CHARS:]}".strip()
        if output not in ("", SILENT):
            task.delivery = self._delivery.answer(task.topic, output, silent=code == 0 and not task.rings)

    async def _run_prompt(self, task: Task) -> None:
        prompt = prompts.TASK.format(name=task.name, schedule=task.schedule, prompt=task.prompt)
        def started(agent: str) -> None:
            if task.last_result != "running" or agent != task.last_agent:
                self.scheduler.begin(task, agent)

        try:
            answer = await self._engine.background(prompt, "task", f"[task {task.name}] {task.prompt}", task.backend,
                                                   topic=task.topic, on_start=started)
        except Exception:
            if task.last_result != "running":
                started(task.backend or self._state.active_backend)
            raise
        turn = answer.turn
        started(turn.backend.name)
        task.last_agent = turn.backend.name
        task.last_result = "succeeded" if turn.ok else "stopped" if turn.stopped else "failed"
        if turn.ok and turn.text.strip() == SILENT:
            return
        if turn.ok:
            text = f"{answer.notice}\n\n{turn.text}" if answer.notice else turn.text
        elif turn.stopped:
            text = f"🛑 Task “{task.name}” stopped."
        else:
            text = f"Task “{task.name}”\n{answer.notice}\n{self._engine.failure_text(turn)}"
        task.delivery = self._delivery.answer(task.topic, text, silent=turn.ok and not task.rings)

    # ── cards ──

    async def announce(self, task: Task, heading: str = "⏰ New task") -> None:
        """Tell the user about a task that an agent just created or changed."""
        await self._buttons.send(task.topic, self._card(task, heading, full=False))

    def list_card(self) -> Card:
        async def close() -> None:
            return None

        def opener(task: Task) -> Button:
            async def show() -> Card:
                return self._card(task)
            return Button(f"{'⏸' if task.next_run is None else '⏰'} {task.name}"[:60], show)

        tasks = self.scheduler.tasks
        lines = [f"{'⏸' if task.next_run is None else '⏰'} **{task.name}** · {self._when(task)}" for task in tasks]
        rows = [[opener(task)] for task in tasks]
        return Card("\n".join(lines) or "No task yet. Ask for one: “every morning at 8, …”",
                    [*rows, [Button("OK", close)]] if rows else [])

    def _when(self, task: Task) -> str:
        upcoming = "paused" if task.next_run is None else (
            f"next {datetime.fromtimestamp(task.next_run, self._config.tz):%a %d %b %H:%M}")
        line = f"`{task.schedule}`, {upcoming}\nLast: "
        if not task.last_started:
            return line + "never"
        started = datetime.fromtimestamp(task.last_started, self._config.tz)
        delivery = "no message" if not task.delivery else (
            "delivery pending" if self._delivery.pending(task.delivery) else "delivered")
        if task.last_result == "check completed":
            delivery = "individual results unknown"
        return f"{line}{started:%Y-%m-%d %H:%M %Z} · {task.last_agent} · {task.last_result} · {delivery}"

    def _card(self, task: Task, heading: str = "⏰ Task", full: bool = True) -> Card:
        agent = self._engine.backends[task.backend].label if task.backend in self._engine.backends else "the active one"
        text = f"{heading}: **{task.name}**\n{self._when(task)}"
        if task.command:
            text += f"\n\n```\n{task.command[:2500]}\n```"
        elif not task.builtin:
            text += f"\nAgent: {agent}\n\n{task.prompt[:2500]}"

        async def keep() -> Card:
            return Card(text)

        async def toggle() -> Card:
            if task.next_run is None:
                self.scheduler.resume(task)
            else:
                self.scheduler.pause(task)
            return self._card(task)

        async def mute() -> Card:
            self.scheduler.update(task, ring=not task.rings)
            return self._card(task)

        async def delete() -> Card:
            self.scheduler.delete(task)
            return Card(f"🗑 Task deleted: {task.name}")

        async def choose_agent() -> Card:
            return self._agent_card(task, heading, full)

        first = [] if task.builtin or task.command else [Button("Agent", choose_agent)]
        rows = [[*first, *([] if task.builtin else [Button("Delete", delete)]), Button("OK", keep)]]
        if full:
            rows.insert(0, [self._run_button(task, text, "Run now"),
                            Button("Resume" if task.next_run is None else "Pause", toggle),
                            *([] if task.builtin else [Button("Mute" if task.rings else "Unmute", mute)])])
        return Card(text, rows)

    def _agent_card(self, task: Task, heading: str, full: bool) -> Card:
        def choice(label: str, name: str | None) -> Button:
            async def choose() -> Card:
                self.scheduler.set_backend(task, name)
                return self._card(task, heading, full)
            return Button(label, choose)

        choices = [choice(backend.label, name) for name, backend in self._engine.installed.items()]
        return Card(f"Which agent runs “{task.name}”?", [[choice("The active one", None)], *([c] for c in choices)])
