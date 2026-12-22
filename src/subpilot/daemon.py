"""The daemon: builds every part, polls Telegram, and answers the agents on the local socket."""

import asyncio
import fcntl
import logging
import signal
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from . import ipc, prompts, webhook
from .backends import create
from .buttons import Buttons
from .commands import Commands
from .config import Config, load, require_telegram
from .delivery import Delivery
from .engine import Engine
from .history import History
from .intake import Intake
from .login import Login
from .paths import Paths
from .questions import Questions
from .review import MemoryReview
from .scheduler import Scheduler
from .state import Message, State
from .task_runs import UPDATES, TaskRuns
from .telegram import Telegram, TelegramError
from .updates import Updates
from .webhook import WebhookServer
from .workspace import Workspace

logger = logging.getLogger(__name__)

_POLL_RETRY_S = 5.0
_HOUSEKEEPING_S = 60.0


class AlreadyRunning(Exception):
    """Another daemon uses the same home directory."""


class Daemon:
    def __init__(self, paths: Paths, config: Config, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.paths = paths
        self.config = config
        self.state = State(paths.state, config)
        self.history = History(paths.history)
        self.workspace = Workspace(paths, config)
        self.telegram = Telegram(config.token, config.user_id, transport)
        self.buttons = Buttons(self.telegram, self.state)
        self.delivery = Delivery(self.telegram, config, paths, self.state)
        self.engine = Engine(config, self.state, self.history, self.workspace, self.telegram, self.buttons,
                             self.delivery, create(config, paths))
        self.questions = Questions(self.buttons)
        self.review = MemoryReview(config, paths, self.state, self.history, self.engine, self.delivery)
        self.updates = Updates(self.engine, self.telegram, self.state)
        self.task_runs = TaskRuns(config, self.engine, self.state, self.buttons, self.delivery,
                                  self.updates.nightly, paths.workspace)
        self.scheduler = self.task_runs.scheduler = Scheduler(paths.tasks, config.tz, self.task_runs.run,
                                                              self.task_runs.interrupted)
        self.commands = Commands(config, paths, self.state, self.engine, self.workspace, self.telegram, self.buttons,
                                 self.task_runs, self.updates, Login(self.telegram, self.buttons, self.questions),
                                 self.review)
        self.intake = Intake(self.telegram, config.user_id, paths.inbox, self._on_message,
                             self.buttons.press, self.engine.correct, self.state)
        self._agent_requests: dict[str, Callable[[dict[str, Any], str, int], Awaitable[dict[str, Any]]]] = {
            "task": self._task, "telegram_send": self._telegram_send,
            "ask_user": self._ask_user}

    async def run(self) -> None:
        """Until cancelled."""
        with Lock(self.paths.lock):
            self.workspace.prepare()
            servers = [await ipc.serve(self.paths.socket, self._on_agent_request)]
            if self.config.webhook.enabled:
                servers.append(await WebhookServer(self.config, self._on_webhook).start())
            self._set_builtin_tasks()
            self.state.interrupted.extend(self.state.pending)
            self.state.pending = []
            self.state.save()
            try:
                async with asyncio.TaskGroup() as group:
                    group.create_task(self._greet())
                    group.create_task(self._poll())
                    group.create_task(self.delivery.loop())
                    group.create_task(self.scheduler.loop())
                    if self.config.memory_review:
                        group.create_task(self.review.loop())
                    group.create_task(self._housekeeping())
            finally:
                for server in servers:
                    server.close()
                await self.intake.shutdown()
                await self.scheduler.shutdown()
                await self.engine.shutdown()
                await self.telegram.close()
                self.paths.socket.unlink(missing_ok=True)

    def _set_builtin_tasks(self) -> None:
        updates = self.config.updates
        self.scheduler.set_builtin(UPDATES, "Updates", updates.schedule, updates.enabled)

    async def _greet(self) -> None:
        """What has to be said or cleaned after a restart."""
        try:
            await self.buttons.remove_stale()
            await self.engine.report_lost_messages()
            if notice := self.state.restart_notice:
                self.state.restart_notice = ""
                self.state.save()
                await self.telegram.send(0, notice)
        except TelegramError as error:
            logger.warning("%s", error)

    async def _poll(self) -> None:
        for topic, text in self.intake.drop_repeated():
            quoted = f"“{' '.join(text.split())[:120]}”" if text else "your attachment"
            self.delivery.answer(topic, f"⚠️ subpilot was interrupted twice while receiving {quoted}. "
                                        "Send it again if you still need it.")
        self.intake.recover()
        while True:
            try:
                updates = await self.telegram.updates(self.state.update_offset)
            except TelegramError as error:
                hint = " (another program uses this bot: give subpilot its own)" if "Conflict" in str(error) else ""
                logger.warning("%s%s", error, hint)
                await asyncio.sleep(_POLL_RETRY_S)
                continue
            if updates:
                messages = [raw for update in updates if (raw := self.intake.accept(update))]
                self.state.incoming.extend(messages)
                self.state.update_offset = updates[-1]["update_id"] + 1
                self.state.save()
                for raw in messages:
                    self.intake.receive(raw)
                for update in updates:
                    if edited := update.get("edited_message"):
                        self.intake.edited(edited)

    async def _housekeeping(self) -> None:
        while True:
            self.workspace.clean_inbox()
            await self.commands.refresh_menu()
            await asyncio.sleep(_HOUSEKEEPING_S)

    async def _on_message(self, message: Message) -> None:
        if not self.engine.select_installed():
            names = ", ".join(self.engine.backends)
            self.delivery.answer(message.topic, f"No agent found. Install one of: {names}. "
                                 "Check PATH or set its path in config.yaml, then send your message again.",
                                 reply_to=message.message_id)
            return
        if await self.commands.handle(message):
            return
        attached = bool(message.files or message.voices)
        answer = prompts.ANSWER_ATTACHED if attached else message.text
        if self.questions.answer_with_text(message.topic, answer) and not attached:
            return
        await self.engine.submit([message])

    async def _on_webhook(self, name: str, payload: str) -> None:
        await webhook.answer_event(self.engine, self.delivery, self.config, name, payload)

    # ── requests of the agents' MCP server ──

    async def _on_agent_request(self, request: dict[str, Any]) -> dict[str, Any]:
        operation = request.get("op")
        if operation == "ping":
            return {"text": "pong"}
        handler = self._agent_requests.get(str(operation))
        if handler is None:
            return {"error": f"unknown tool {operation!r}"}
        # An agent that does not pass SUBPILOT_RUN on to its children is taken for the chat's turn.
        turn = self.engine.turns.get(str(request.get("run"))) or self.engine.current
        try:
            return await handler(request, str(request.get("agent")), turn.topic if turn else 0)
        except (ValueError, KeyError, TelegramError) as error:
            return {"error": str(error)}

    async def _ask_user(self, request: dict[str, Any], agent: str, topic: int) -> dict[str, Any]:
        arguments = request["arguments"]
        options = [str(option)[:60] for option in arguments.get("options") or ()][:8]
        return {"text": await self.questions.ask(topic, str(arguments["question"]), options)}

    async def _telegram_send(self, request: dict[str, Any], agent: str, topic: int) -> dict[str, Any]:
        arguments = request["arguments"]
        if text := str(arguments.get("text") or "").strip():
            self.state.track(str(request.get("run")), await self.telegram.send(topic, text))
        if file := arguments.get("file"):
            if problem := await self.delivery.file(topic, Path(str(file)).expanduser(),
                                                    str(request.get("run"))):
                return {"error": problem}
        elif not text:
            raise ValueError("give a text or a file")
        return {"text": "Sent."}

    async def _task(self, request: dict[str, Any], agent: str, topic: int) -> dict[str, Any]:
        arguments = request["arguments"]
        action = arguments.get("action")
        schedule, prompt, command = (str(arguments.get(key) or "") for key in ("schedule", "prompt", "command"))
        ring = arguments.get("ring")
        if action == "list":
            lines = [f"{task.id}: {task.name} ({task.schedule}{', paused' if task.next_run is None else ''})\n"
                     f"  {f'command: {task.command}' if task.command else task.prompt}"
                     for task in self.scheduler.tasks]
            return {"text": "\n".join(lines) or "No task."}
        if action == "create":
            backend = arguments.get("agent")
            if backend is not None and backend not in self.engine.installed:
                raise ValueError(f"{backend} is not installed or enabled")
            task = self.scheduler.add(str(arguments.get("name") or ""), schedule, prompt, backend, topic, command, ring)
            await self.task_runs.announce(task)
            first = f"{datetime.fromtimestamp(task.next_run or 0, self.config.tz):%Y-%m-%d %H:%M %Z}"
            return {"text": f"Task {task.id} created, first run {first}. The user was shown its details."}
        task = self.scheduler.get(str(arguments.get("id")))
        if action == "run":
            return {"text": f"{task.name}: " + ("started." if self.scheduler.start(task) else "already running.")}
        if action == "update":
            self.scheduler.update(task, schedule, prompt, command, ring)
            await self.task_runs.announce(task, "⏰ Task changed")
            return {"text": f"{task.name}: update done. The user was shown its details."}
        change = {"pause": self.scheduler.pause, "resume": self.scheduler.resume, "delete": self.scheduler.delete}
        if action not in change:
            raise ValueError(f"unknown action {action!r}")
        change[action](task)
        return {"text": f"{task.name}: {action} done."}


class Lock:
    """An exclusive lock on a file, released by the system when the process ends."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def __enter__(self) -> None:
        self._file = self._path.open("w")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AlreadyRunning(f"subpilot already runs with {self._path.parent}") from None

    def __exit__(self, *_: object) -> None:
        self._file.close()


async def run(paths: Paths) -> None:
    """Run the daemon until SIGTERM or SIGINT. Raises ConfigError, AlreadyRunning or TelegramError at the start."""
    config = load(paths)
    require_telegram(config)
    daemon = Daemon(paths, config)
    main = asyncio.current_task()
    assert main is not None
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, main.cancel)
    me = await daemon.telegram.call("getMe")
    await daemon.telegram.call("deleteWebhook")  # a bot that had a webhook receives nothing by polling
    logger.info("connected as @%s", me.get("username"))
    try:
        await daemon.run()
    except asyncio.CancelledError:
        logger.info("stopped")
