"""Questions an agent asks the user in Telegram, and the approval of dangerous commands. No answer means no."""

import asyncio
import logging
import re
import time
from pathlib import Path

from .approvals import matching_pattern
from .backends import Backend
from .buttons import Button, Buttons, Card
from .config import Config
from .state import State
from .telegram import Telegram

logger = logging.getLogger(__name__)

NO_ANSWER = "No answer after 10 minutes. Take it as a no."
_SHOWN_COMMAND = 3000


class Questions:
    def __init__(self, telegram: Telegram, buttons: Buttons, state: State, config: Config, out: Path) -> None:
        self._telegram = telegram
        self._buttons = buttons
        self._state = state
        self._config = config
        self._out = out
        self._waiting_for_text: dict[int, asyncio.Future[str | None]] = {}  # per topic

    async def ask(self, topic: int, question: str, options: list[str]) -> str:
        """Ask, and wait for a button or for the user's next message in the topic."""
        answer = await self.wait(topic, f"❓ {question}", options, accept_text=True)
        return NO_ANSWER if answer is None else answer

    def answer_with_text(self, topic: int, text: str) -> bool:
        """Give the user's message to the question waiting in this topic. False when there is none."""
        future = self._waiting_for_text.get(topic)
        if future is None or future.done() or not text:
            return False
        future.set_result(text)
        return True

    async def approve(self, backend: Backend, topic: int, command: str) -> str:
        """Why the command must not run, or "" when it may."""
        self._state.hooks_seen[backend.name] = time.time()
        self._state.save()
        if not self._config.approvals.enabled or not matching_pattern(self._config.approval_patterns, command):
            return ""
        shown = command
        if len(command) > _SHOWN_COMMAND:  # the user must be able to read all of it
            shown = f"{command[:_SHOWN_COMMAND]}\n[…cut: the whole command is in the file above]"
            file = self._out / f"command-{time.time():.0f}.txt"
            file.write_text(command, encoding="utf-8")
            await self._telegram.send_file(topic, file)
        fence = "`" * max([3, *(len(run) + 1 for run in re.findall("`+", shown))])
        text = f"⚠️ {backend.mark} **{backend.label}** wants to run:\n{fence}\n{shown}\n{fence}"
        answer = await self.wait(topic, text, ["Allow", "Deny"], accept_text=False)
        logger.info("approval for %s: %s", backend.name, answer)
        if answer == "Allow":
            return ""
        reason = "did not answer within 10 minutes" if answer is None else "denied this command"
        return f"The user {reason}. Do not run it or work around it: tell the user what you could not do."

    async def wait(self, topic: int, text: str, options: list[str], accept_text: bool,
                   withdrawn: str = "⌛ Withdrawn: the agent stopped.",
                   expired: str = "⌛ No answer: taken as a no.") -> str | None:
        """The option pressed or the text sent, None after 10 minutes. The last two are notes left on the message."""
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        def button(option: str) -> Button:
            async def choose() -> Card:
                if not future.done():
                    future.set_result(option)
                return Card(f"{text}\n\n→ **{option}**")
            return Button(option, choose)

        if accept_text:
            self._waiting_for_text[topic] = future
        rows = [[button(option)] for option in options] if accept_text else [[button(option) for option in options]]

        def give_up() -> None:
            if not future.done():
                future.set_result(None)

        key = await self._buttons.send(topic, Card(text, rows), on_expire=give_up, expired_note=expired)
        try:
            return await future
        finally:
            if self._waiting_for_text.get(topic) is future:
                del self._waiting_for_text[topic]
            await self._buttons.close(key, withdrawn if future.cancelled() else "")
