"""Questions an agent asks the user in Telegram. No answer within 10 minutes means no, and the agent goes on."""

import asyncio

from .buttons import Button, Buttons, Card

NO_ANSWER = "No answer after 10 minutes. Take it as a no."
_EXPIRED = "⌛ I went on without your answer. You can still send it as a message."


class Questions:
    def __init__(self, buttons: Buttons) -> None:
        self._buttons = buttons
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

    async def wait(self, topic: int, text: str, options: list[str], accept_text: bool,
                   withdrawn: str = "⌛ Withdrawn: the agent stopped.", expired: str = _EXPIRED) -> str | None:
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

        def give_up() -> None:
            if not future.done():
                future.set_result(None)

        card = Card(text, [[button(option)] for option in options])
        key = await self._buttons.send(topic, card, on_expire=give_up, expired_note=expired)
        try:
            return await future
        finally:
            if self._waiting_for_text.get(topic) is future:
                del self._waiting_for_text[topic]
            await self._buttons.close(key, withdrawn if future.cancelled() else "")
