"""One answer from an agent, whatever it takes: retries, a lost session, messages that join on the way."""

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import prompts
from .backends import Backend
from .run import Failure, Run, execute

RETRY_DELAY_S = 5.0


@dataclass
class Turn:
    backend: Backend
    topic: int
    # Builds the prompt. Called again when the session was lost, to include the recent exchanges.
    prompt: Callable[[], str]
    cwd: Path
    env: dict[str, str]
    timeout_s: float
    model: str | None = None
    effort: str | None = None
    session: str | None = None
    fork: bool = False
    in_chat: bool = False  # the user is waiting for it, unlike a task
    conversation_id: str = ""
    on_session: Callable[[str | None], None] = lambda session: None
    on_ready: Callable[[], None] = lambda: None  # the agent runs: messages can join from now on
    # Takes the messages that wait to join the turn, as one text ("" when there is none).
    take_messages: Callable[[], Awaitable[str]] | None = None

    id: str = field(default_factory=lambda: secrets.token_hex(8))
    started: float = field(default_factory=time.time)
    stopped: bool = False
    notice: str = ""  # one line for the user about how the answer was obtained
    run: Run = field(init=False)
    _earlier_texts: list[str] = field(default_factory=list)  # said before each pause
    _earlier_actions: list[str] = field(default_factory=list)
    _pause_wanted: bool = False

    def __post_init__(self) -> None:
        self.run = self._new_run()

    # ── what happened ──

    @property
    def ok(self) -> bool:
        return self.run.ok and not self.stopped

    @property
    def text(self) -> str:
        """The answer, or what was said so far when there is none."""
        last = self.run.result.text if self.run.result and self.run.result.ok else self.run.said
        return "\n\n".join(text for text in (*self._earlier_texts, last) if text)

    @property
    def actions(self) -> list[str]:
        return [*self._earlier_actions, *self.run.actions]

    @property
    def failure(self) -> Failure | None:
        if self.ok or self.stopped or self.run.timed_out:
            return None
        return self.backend.classify(self.run.error)

    @property
    def seconds(self) -> int:
        return int(time.time() - self.started)

    # ── acting on it while it runs ──

    async def stop(self) -> None:
        self.stopped = True
        await self.run.stop()

    async def send(self, text: str) -> bool:
        """Give a message to an agent that takes them while it works."""
        return await self.run.send(self.backend.input_line(text))

    def request_pause(self) -> None:
        """Pause the agent when its current action ends, to hand it the messages of take_messages."""
        self._pause_wanted = True
        self.run.pause_requested = True

    # ── running ──

    async def execute(self) -> None:
        await self._attempt(self.prompt())
        if self.failure is Failure.SATURATED and await self._compact():
            await self._attempt(self.prompt())
        if self.failure in (Failure.LOST, Failure.SATURATED) and self.session:
            self.notice = f"♻️ {self.backend.label}'s session was lost: new one, with the recent exchanges."
            self.session, self.fork = None, False
            self.on_session(None)
            await self._attempt(self.prompt())
        elif self.failure is Failure.TRANSIENT:
            self._earlier_actions.extend(self.run.actions)
            await asyncio.sleep(RETRY_DELAY_S)
            await self._attempt(self.prompt())
        if self.ok and self.backend.leaked_reasoning(self.run):
            await self._attempt(prompts.ANSWER_ONLY)

    def _new_run(self) -> Run:
        return Run(self.id, self.model, self.effort, self.session, self.fork, self._session_reported, self.on_ready)

    def _session_reported(self, session: str) -> None:
        self.session, self.fork = session, False
        self.on_session(session)

    async def _attempt(self, prompt: str) -> None:
        """One run of the CLI, plus one more each time it is paused for new messages."""
        while not self.stopped:
            self.run = self._new_run()
            self.run.pause_requested = self._pause_wanted
            await execute(self.run, self.backend, prompt, self.cwd, self.env, self.started + self.timeout_s)
            if not self.run.paused or self.take_messages is None:
                return
            self._pause_wanted = False
            self._earlier_texts += [self.run.said] if self.run.said else []
            self._earlier_actions += self.run.actions
            message = await self.take_messages()
            prompt = prompts.JOINED.format(message=message) if message else prompts.CARRY_ON

    async def _compact(self) -> bool:
        """Have the CLI summarize its session in place. True when it did."""
        if not self.session or "compact" not in self.backend.forwarded or self.stopped:
            return False
        self.run = self._new_run()
        await execute(self.run, self.backend, "/compact", self.cwd, self.env, self.started + self.timeout_s)
        return self.run.compacted and not self.stopped
