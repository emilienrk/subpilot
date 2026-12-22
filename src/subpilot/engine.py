"""The chat: one queue of messages, answered one turn at a time by the active agent, and the turns that run beside it.

Side questions, scheduled tasks and webhooks do not go through the queue."""

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import prompts, voice
from .backends import Backend
from .buttons import Button, Buttons, Card
from .config import Config
from .delivery import Delivery
from .history import Exchange, History, missed_by
from .live_view import live_view, typing
from .process import agent_environment
from .run import Failure
from .state import Conversation, Message, Notice, Session, State
from .telegram import Telegram, TelegramError
from .turn import Turn
from .workspace import Workspace

logger = logging.getLogger(__name__)

_ERROR_CHARS = 800
NOTICE_RETRY_S = 30.0
_TOPIC_NAME = re.compile(r"\s*^\W*TOPIC:\W*(.+?)[\s`*]*\Z", re.M)
_HINTS = {
    Failure.LOGIN: "It has to sign in again: /login",
    Failure.TRANSIENT: "Its service has a problem right now.",
}


@dataclass
class BackgroundAnswer:
    turn: Turn
    notice: str  # the switches to another agent, if any


class AgentUnavailable(Exception):
    """No installed agent can run this task or webhook."""


class Engine:
    def __init__(self, config: Config, state: State, history: History, workspace: Workspace, telegram: Telegram,
                 buttons: Buttons, delivery: Delivery, backends: dict[str, Backend]) -> None:
        self._config = config
        self._state = state
        self._history = history
        self._workspace = workspace
        self._telegram = telegram
        self._buttons = buttons
        self._delivery = delivery
        self.backends = backends
        self.select_installed()
        self.queue: list[Message] = []
        self.current: Turn | None = None
        self._taken: list[Message] = []  # the messages of the current turn
        self._joined_texts: list[str] = []  # those that joined it after it began
        self._stop_requested = False  # also covers a turn that is still being prepared
        self._worker: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()
        self._background_lock = asyncio.Lock()
        self.turns: dict[str, Turn] = {}  # every running turn, by id
        self.scripts: set[asyncio.Task[tuple[int, str, str]]] = set()  # the running commands of script tasks
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def installed(self) -> dict[str, Backend]:
        return {name: backend for name, backend in self.backends.items() if backend.find_binary()}

    def select_installed(self) -> bool:
        installed = self.installed
        if not installed:
            return False
        if self._state.active_backend not in installed:
            default = self._config.default_backend
            self._state.active_backend = default if default in installed else next(iter(installed))
        return True

    # ── the queue ──

    @property
    def busy(self) -> bool:
        return bool(self.turns or self.queue)

    async def submit(self, messages: list[Message]) -> None:
        """Queue messages. During a turn of the same conversation, they join that turn."""
        for message in messages:
            if not message.conversation_id:
                conversation = self._state.topic(message.topic).current
                message.conversation_id = conversation.id
                if not conversation.title:
                    conversation.title = " ".join(message.text.split())[:60] or "Attachment"
        self.queue += messages
        for message in messages:
            self._state.received(message.message_id)
        self._save_pending()
        if self._start_worker():
            return
        if self.current is not None:
            self._offer_waiting(self.current)

    async def correct(self, message_id: int, text: str) -> None:
        """The user edited a message: change it while it waits, or tell the agent at work. Once answered, it stays."""
        for message in self._taken:
            if message.message_id == message_id and message.text != text and not message.as_is:
                message.text = text
                await self.submit([Message(message.topic, message_id, prompts.EDITED.format(text=text),
                                           conversation_id=message.conversation_id)])
                return
        for message in self.queue:
            if message.message_id == message_id and not message.as_is:
                message.text = text
                self._save_pending()
                return

    def _start_worker(self) -> bool:
        if self._worker is not None and not self._worker.done():
            return False
        self._worker = asyncio.create_task(self._drain())
        return True

    def _offer_waiting(self, turn: Turn) -> None:
        """Let the waiting messages join the turn, now or when its current action ends."""
        if not self.queue or not self._can_join(self.queue[0], turn):
            return
        if turn.backend.live_input:
            self.spawn(self._send_waiting(turn))
        else:
            turn.request_pause()

    def spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Run something beside the chat, and log its failure."""
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._spawned_done)

    def _spawned_done(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            logger.error("background work failed", exc_info=error)

    def _can_join(self, message: Message, turn: Turn) -> bool:
        return (not message.as_is and not (self._taken and self._taken[0].as_is) and message.topic == turn.topic
                and message.conversation_id == turn.conversation_id
                and self._state.active_backend == turn.backend.name)

    def _take_waiting(self, turn: Turn) -> list[Message]:
        """Move the messages that can join the turn out of the queue, up to the first that cannot."""
        taken: list[Message] = []
        while self.queue and self._can_join(self.queue[0], turn):
            taken.append(self.queue.pop(0))
        self._taken += taken
        return taken

    async def _send_waiting(self, turn: Turn) -> None:
        """Write the waiting messages to an agent that takes them while it works."""
        async with self._send_lock:
            while turn.run.takes_input and (messages := self._take_waiting(turn)):
                text = await self._compose(messages, turn.backend)
                if not await turn.send(text):  # the turn just ended: they open the next one
                    self._taken[:] = [message for message in self._taken if message not in messages]
                    self.queue[:0] = messages
                    self._start_worker()
                    return
                self._joined_texts.append(text)

    async def _join_after_pause(self, turn: Turn) -> str:
        messages = self._take_waiting(turn)
        if not messages:
            return ""
        text = await self._compose(messages, turn.backend)
        self._joined_texts.append(text)
        return text

    async def _drain(self) -> None:
        while self.queue:
            first = self.queue.pop(0)
            batch = [first]
            while (not first.as_is and self.queue and not self.queue[0].as_is
                   and self.queue[0].conversation_id == first.conversation_id):
                batch.append(self.queue.pop(0))
            self._taken, self._joined_texts, self._stop_requested = batch, [], False
            try:
                async with typing(self._telegram, first.topic):
                    await self._chat_turn(first.topic)
            except Exception as error:
                logger.exception("turn failed")
                await self._offer_retry(first.topic, f"❌ {type(error).__name__}: {error}", self._taken)
            finally:
                self.current = None
                # Not on a shutdown: the next start tells the user about the pending messages.
                task = asyncio.current_task()
                if task is None or not task.cancelling():
                    self._taken = []
                    self._save_pending()

    def _save_pending(self) -> None:
        self._state.pending = [*self._taken, *self.queue]
        self._state.save()

    async def stop(self) -> str:
        """Stop the chat's turns and empty the queue; with nothing there, stop the running tasks."""
        dropped, self.queue = self.queue, []
        preparing = bool(self._taken) and self.current is None
        self._stop_requested = True
        self._save_pending()
        stopped = [turn for turn in self.turns.values() if turn.in_chat]
        scripts: list[asyncio.Task[tuple[int, str, str]]] = []
        if not (stopped or dropped or preparing):
            stopped, scripts = list(self.turns.values()), list(self.scripts)
        for script in scripts:
            script.cancel()
        await asyncio.gather(*(turn.stop() for turn in stopped))
        await asyncio.gather(*scripts, return_exceptions=True)
        if not (stopped or scripts or dropped or preparing):
            return "Nothing is running."
        return "🛑 Stopped." + (f" {len(dropped)} queued message(s) dropped." if dropped else "")

    async def undo(self, topic: int) -> list[int] | None:
        """Forget the last exchange of the conversation, or stop it first. Returns its messages, None without any."""
        conversation = self._state.topic(topic).current

        def running() -> bool:
            return any(message.conversation_id == conversation.id for message in self._taken)

        waiting = [message for message in self.queue if message.conversation_id == conversation.id]
        self.queue = [message for message in self.queue if message.conversation_id != conversation.id]
        messages = [identifier for message in waiting for identifier in message.ids]
        only_waiting = bool(waiting) and not running()
        if running():
            self._stop_requested = True
            if self.current is not None:
                await self.current.stop()
            while running():
                await asyncio.sleep(0.05)
        turns: set[str] = set()
        for turn, shown in reversed(list(self._state.shown.items())):
            if only_waiting or shown.conversation_id != conversation.id:
                continue
            if turns and not set(messages) & set(shown.messages):
                break  # the same messages can have had several turns: a failure, then a retry
            turns.add(turn)
            messages += self._state.shown.pop(turn).messages
        if turns:
            self._delivery.cancel(turns)
            self._history.forget(turns, conversation.id)
            conversation.sessions.clear()  # the next message opens new ones, with the exchanges that are left
            conversation.last_messages = []
        if not self._history.conversation(conversation.id):
            conversation.title = ""
        self._save_pending()
        return list(dict.fromkeys(messages)) if turns or waiting else None

    async def shutdown(self) -> None:
        for task in (self._worker, *self._tasks):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    # ── a chat turn ──

    async def _chat_turn(self, topic: int) -> None:
        conversation = self._state.topic(topic).conversation(self._taken[0].conversation_id)
        backend = self.backends[self._state.active_backend]
        messages = self._taken
        text = await self._compose(messages, backend)
        conversation.last_messages = messages  # the same list: messages that join are retried too
        self._save_pending()
        await asyncio.to_thread(self._workspace.prepare)
        session = conversation.sessions.get(backend.name)

        def on_session(identifier: str | None) -> None:
            if identifier is None:
                conversation.sessions.pop(backend.name, None)
            elif backend.name in conversation.sessions:
                conversation.sessions[backend.name].id = identifier
            else:
                conversation.sessions[backend.name] = Session(identifier, self._workspace.memory_digests())
            self._state.save()

        def prompt() -> str:
            if messages[0].as_is:
                return text
            name = [prompts.NAME_TOPIC] if self._state.topic(topic).unnamed else []
            return "\n\n".join([*self._context(backend.name, conversation), *name, text, *self._joined_texts])

        turn = self._turn(backend, topic, prompt, self._state.model_for(backend.name),
                          session.id if session else None)
        turn.in_chat = True
        turn.conversation_id = conversation.id
        self._state.begin_turn(turn.id, conversation.id)
        turn.on_session = on_session
        turn.take_messages = lambda: self._join_after_pause(turn)
        turn.on_ready = lambda: self._offer_waiting(turn)
        turn.stopped = self._stop_requested
        self.current = turn
        last_id = messages[-1].message_id
        async with live_view(self._telegram, turn, self._state.verbose, last_id) as live:
            await self._execute(turn)
        self.current = None
        self._state.track(turn.id, [*(identifier for message in messages for identifier in message.ids), *live])
        if turn.ok and self._state.topic(topic).unnamed:
            self._name_topic(turn, conversation.title)
        if turn.ok and backend.name in conversation.sessions:
            # What the agent read or wrote during the turn is known to it.
            current = conversation.sessions[backend.name]
            current.seen = self._workspace.memory_digests()
            current.context = turn.run.context
            if not current.context.model:
                current.context.model = turn.model or ""
        typed = {str(m.message_id): m.text for m in messages if m.typed and m.message_id and m.text.strip()}
        conversation.last_activity = time.time()
        self._record(turn, "chat", "\n\n".join([text, *self._joined_texts]), typed)
        spoke = any(message.voices for message in messages)
        await self._report(turn, messages, spoken=self._config.voice.replies == "always"
                           or (self._config.voice.replies == "mirror" and spoke))

    def _name_topic(self, turn: Turn, default: str) -> None:
        """Take the name out of the answer."""
        assert turn.run.result is not None
        name = _TOPIC_NAME.search(turn.run.result.text)
        if name:
            turn.run.result.text = turn.run.result.text[:name.start()]
        self._state.topic(turn.topic).unnamed = False
        self.spawn(self._telegram.rename_topic(turn.topic, (name[1] if name else default)[:60]))

    def _turn(self, backend: Backend, topic: int, prompt: Callable[[], str], model: str | None,
              session: str | None = None, fork: bool = False) -> Turn:
        return Turn(backend, topic, prompt, self._workspace.paths.workspace, agent_environment(self._config),
                    self._config.turn_timeout_minutes * 60, model, self._state.effort, session, fork)

    async def _execute(self, turn: Turn) -> None:
        self.turns[turn.id] = turn
        try:
            await turn.execute()
        finally:
            del self.turns[turn.id]
        if isinstance(turn.run.usage, dict):
            self._state.usage[turn.backend.name] = {**turn.run.usage, "observed_at": time.time()}
            self._state.save()

    def _context(self, backend: str, conversation: Conversation) -> list[str]:
        """What opens a message: changed memory files, the exchanges this agent missed, and the time."""
        session = conversation.sessions.get(backend)
        exchanges = self._history.context(conversation.id, backend if session else None)
        blocks = [self._workspace.memory_changes(session.seen)] if session is not None else []
        if exchanges:
            blocks.append(prompts.PREVIOUS_EXCHANGES.format(exchanges=exchanges))
        blocks.append(f"({datetime.now(self._config.tz):%A %d %B %Y, %H:%M %Z})")
        return [block for block in blocks if block]

    def misses_context(self, topic: int) -> bool:
        """The active agent has not seen the latest exchanges of this conversation."""
        conversation = self._state.topic(topic).current
        backend = self._state.active_backend
        exchanges = self._history.conversation(conversation.id)
        return bool(exchanges if backend not in conversation.sessions else missed_by(backend, exchanges))

    async def _compose(self, messages: list[Message], backend: Backend) -> str:
        """The messages as one text for the agent, voice notes and files included."""
        texts = [await self._compose_one(message, backend) for message in messages]
        if len(texts) == 1:
            return texts[0]
        return prompts.SEVERAL_MESSAGES.format(
            messages="\n\n".join(f"{number}. {text}" for number, text in enumerate(texts, 1)))

    async def _compose_one(self, message: Message, backend: Backend) -> str:
        parts, files = [message.text] if message.text else [], list(message.files)
        for note in message.voices:
            transcript = "" if backend.hears_audio else await voice.transcribe(Path(note), self._config.voice.stt_model)
            parts.append(transcript or (
                prompts.VOICE_AS_AUDIO if backend.hears_audio else prompts.VOICE_NOT_TRANSCRIBED))
            files += [] if transcript else [note]
        text = "\n".join(parts) or prompts.LOOK_AT_FILES
        if message.quoted:
            text = prompts.QUOTED.format(quoted=message.quoted, text=text)
        return prompts.FILES.format(text=text, files="\n".join(f"- {file}" for file in files)) if files else text

    # ── its answer ──

    def _record(self, turn: Turn, kind: str, user: str, typed: dict[str, str] | None = None) -> None:
        if turn.ok or turn.text:
            answer = turn.text if turn.ok else f"{turn.text}\n[interrupted]"
            self._history.append(Exchange(time.time(), kind, turn.topic, turn.backend.name, user, answer,
                                          turn.conversation_id, typed or {}, turn.id))

    async def _report(self, turn: Turn, messages: list[Message], spoken: bool = False) -> None:
        reply_to = messages[-1].message_id if messages else None
        if turn.ok:
            text = f"{turn.notice}\n\n{turn.text}" if turn.notice else turn.text
            if messages is self._taken:
                self._state.pending = list(self.queue)
            hint = self._init_hint() if messages is self._taken else ""
            self._delivery.answer(turn.topic, text, reply_to, spoken, hint, turn.id)
            if messages is self._taken:
                self._taken = []
        elif turn.stopped:
            logger.info("turn stopped by the user")  # /stop already answered
        elif turn.failure is Failure.QUOTA:
            await self._offer_other_agents(turn, messages)
        else:
            text = self.failure_text(turn)
            if problem := await turn.backend.version_problem():
                text += f"\n\n{turn.backend.label}: {problem}"
            await self._offer_retry(turn.topic, text, messages)

    def failure_text(self, turn: Turn) -> str:
        label = f"{turn.backend.mark} {turn.backend.label}"
        if turn.run.timed_out:
            text = f"⌛ {label} gave no answer in {self._config.turn_timeout_minutes} min and was stopped."
        else:
            text = f"❌ {label}: {turn.run.error[-_ERROR_CHARS:]}"
        hint = _HINTS.get(turn.failure) if turn.failure else None
        last = "\n".join(turn.actions[-5:])
        return "\n\n".join(part for part in (text, hint, f"Last actions:\n{last}" if last else "") if part)

    async def _offer_retry(self, topic: int, text: str, messages: list[Message]) -> None:
        notice = Notice(text, list(messages))
        self._state.notices.append(notice)
        if messages is self._taken:
            self._taken = []
        self._save_pending()
        self.spawn(self._send_notice(topic, notice))

    async def _send_notice(self, topic: int, notice: Notice) -> None:
        while True:
            try:
                await self._retry_card(topic, notice.text, notice.messages)
            except TelegramError as error:
                logger.warning("retry notice failed: %s", error)
                await asyncio.sleep(NOTICE_RETRY_S)
            else:
                self._state.notices.remove(notice)
                self._state.save()
                return

    async def _retry_card(self, topic: int, text: str, messages: list[Message]) -> None:
        again = list(messages)

        async def retry() -> None:
            await self.submit(again)

        await self._buttons.send(topic, Card(text, [[Button("🔁 Retry", retry)]] if again else []))

    async def _offer_other_agents(self, turn: Turn, messages: list[Message]) -> None:
        again = list(messages)

        def continue_with(name: str) -> Button:
            async def switch() -> None:
                self.switch_backend(name)
                await self.submit(again)
            return Button(f"Continue with {self.backends[name].label}", switch)

        others = [[continue_with(name)] for name in self.installed if name != turn.backend.name]
        text = f"⛔ {turn.backend.label}'s quota is used up: {turn.run.error[-_ERROR_CHARS:]}"
        await self._buttons.send(turn.topic, Card(text, others))

    def switch_backend(self, name: str) -> None:
        self._state.active_backend = name
        self._state.save()

    def _init_hint(self) -> str:
        if not self._state.init_suggested:
            self._state.init_suggested = True
            if self._workspace.memory_is_default():
                return "💡 I know nothing about you yet. /init asks you a few questions."
        return ""

    async def report_lost_messages(self) -> None:
        """After a restart during a turn."""
        for notice in self._state.notices:
            self.spawn(self._send_notice(notice.messages[0].topic, notice))
        lost = self._state.interrupted
        while lost:
            topic = lost[0].topic
            identifier = lost[0].conversation_id
            messages = [message for message in lost if message.conversation_id == identifier]
            quoted = " ".join((messages[0].text or "your message").split())[:120]
            try:
                await self._retry_card(topic, f"⚠️ subpilot restarted: the answer to “{quoted}” is lost.", messages)
            except TelegramError as error:
                logger.warning("interruption notice failed: %s", error)
                await asyncio.sleep(NOTICE_RETRY_S)
                continue
            lost[:] = [message for message in lost if message.conversation_id != identifier]
            self._state.save()

    # ── beside the queue ──

    async def side_question(self, message: Message) -> None:
        """/btw: answered now, in a copy of the conversation when the agent can make one."""
        if message.message_id:
            self._telegram.always_quote.add(message.message_id)
        conversation = self._state.topic(message.topic).conversation(message.conversation_id)
        backend = self.backends[self._state.active_backend]
        session = conversation.sessions.get(backend.name) if backend.can_fork else None
        question = await self._compose([message], backend)

        def prompt() -> str:
            if turn.fork:
                return prompts.SIDE_FORK.format(question=question)
            exchanges = self._history.context(conversation.id)
            return prompts.SIDE_FRESH.format(exchanges=exchanges or "(none)", question=question)

        turn = self._turn(backend, message.topic, prompt, self._state.model_for(backend.name),
                          session.id if session else None, fork=session is not None)
        turn.in_chat = True
        turn.conversation_id = conversation.id
        async with typing(self._telegram, message.topic):
            await asyncio.to_thread(self._workspace.prepare)
            await self._execute(turn)
        self._record(turn, "btw", question)
        await self._report(turn, [message])

    async def background(self, prompt: str, kind: str, recorded: str, backend: str | None = None,
                         topic: int = 0, on_start: Callable[[str], None] | None = None) -> BackgroundAnswer:
        """Run in a fresh conversation, with at most one explicit fallback for tasks and webhooks."""
        async def attempt(name: str, model: str | None) -> Turn:
            await asyncio.to_thread(self._workspace.prepare)
            turn = self._turn(self.backends[name], topic, lambda: prompt, model)
            if on_start:
                turn.on_ready = lambda: on_start(name)
            await self._execute(turn)
            return turn

        async with self._background_lock:
            name = backend or self._state.active_backend
            model = self._state.model_for(name)
            fallback = self._config.fallback if kind in ("task", "webhook") else None
            notice = ""
            turn = None
            if name not in self.installed:
                notice = f"⛔ {name} is not installed or enabled."
            else:
                turn = await attempt(name, model)
                if turn.failure is Failure.QUOTA:
                    notice = f"⛔ {turn.backend.label}'s quota is used up."
                elif turn.failure in (Failure.LOGIN, Failure.TRANSIENT, Failure.SATURATED):
                    notice = f"⛔ {turn.backend.label} is unavailable."
            if notice:
                if not fallback or (fallback.agent, fallback.model) == (name, model):
                    notice += " No other fallback configured."
                elif fallback.agent not in self.installed:
                    notice += f" Fallback {fallback.agent} is not installed."
                else:
                    notice += f" Fallback: {self.backends[fallback.agent].label} ({fallback.model})."
                    if turn and turn.actions:
                        prompt = prompts.FALLBACK.format(actions="\n".join(turn.actions), prompt=prompt)
                    turn = await attempt(fallback.agent, fallback.model)
            if turn is None:
                raise AgentUnavailable(notice)
            self._record(turn, kind, recorded)
            return BackgroundAnswer(turn, notice)
