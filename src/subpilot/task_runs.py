"""What happens when a scheduled task runs, and the Telegram cards that show tasks."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from . import prompts
from .buttons import Button, Buttons, Card
from .config import Config
from .delivery import RETRY_S, SILENT, Delivery
from .engine import Engine
from .scheduler import Scheduler, Task
from .state import State
from .telegram import TelegramError

REVIEW, UPDATES = "review", "updates"


class TaskRuns:
    def __init__(self, config: Config, engine: Engine, state: State, buttons: Buttons, delivery: Delivery,
                 builtins: dict[str, Callable[[], Awaitable[tuple[bool, bool] | None]]]) -> None:
        self._config = config
        self._engine = engine
        self._state = state
        self._buttons = buttons
        self._delivery = delivery
        self._builtins = builtins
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
                self.scheduler.begin(task, "installed CLIs" if task.id == UPDATES else self._state.active_backend)
                outcome = await self._builtins[task.id]()
                if outcome is None:
                    task.last_result = "check completed"
                else:
                    worked, notified = outcome
                    task.last_result = "succeeded" if worked else "failed"
                    if notified:
                        task.delivery = "sent"
            else:
                await self._run_prompt(task)
        except Exception as error:
            text = f"❌ Task “{task.name}” failed: {type(error).__name__}: {error}"
            task.delivery = self._delivery.answer(task.topic, text)
            raise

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
        footer = self._engine.footer(turn, f"⏰ {task.name}")
        if turn.ok:
            text = f"{answer.notice}\n\n{turn.text}" if answer.notice else turn.text
        elif turn.stopped:
            text = "🛑 Stopped."
        else:
            text = f"{answer.notice}\n{self._engine.failure_text(turn)}".strip()
        task.delivery = self._delivery.answer(task.topic, text, footer)

    # ── cards ──

    async def announce(self, task: Task) -> None:
        """Tell the user about a task that was just created."""
        await self._buttons.send(task.topic, self._card(task, heading="⏰ New task", full=False))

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
        text += "" if task.builtin else f"\nAgent: {agent}\n\n{task.prompt[:2500]}"

        async def keep() -> Card:
            return Card(text)

        async def toggle() -> Card:
            if task.next_run is None:
                self.scheduler.resume(task)
            else:
                self.scheduler.pause(task)
            return self._card(task)

        async def delete() -> Card:
            self.scheduler.delete(task)
            return Card(f"🗑 Task deleted: {task.name}")

        async def choose_agent() -> Card:
            return self._agent_card(task, heading, full)

        first = [] if task.builtin else [Button("Agent", choose_agent), Button("Delete", delete)]
        rows = [[*first, Button("OK", keep)]]
        if full:
            rows.insert(0, [self._run_button(task, text, "Run now"),
                            Button("Resume" if task.next_run is None else "Pause", toggle)])
        return Card(text, rows)

    def _agent_card(self, task: Task, heading: str, full: bool) -> Card:
        def choice(label: str, name: str | None) -> Button:
            async def choose() -> Card:
                self.scheduler.set_backend(task, name)
                return self._card(task, heading, full)
            return Button(label, choose)

        choices = [choice(backend.label, name) for name, backend in self._engine.installed.items()]
        return Card(f"Which agent runs “{task.name}”?", [[choice("The active one", None)], *([c] for c in choices)])
