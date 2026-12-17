"""Sends an agent's answer: text, files named by MEDIA: lines, footer, and voice."""

import asyncio
import logging
import re
import time
from pathlib import Path

from . import markdown, voice
from .config import Config
from .paths import Paths
from .state import Answer, State
from .telegram import Refused, Telegram, TelegramError

SILENT = "[SILENT]"
RETRY_S = 30.0
logger = logging.getLogger(__name__)
_LONG_ANSWER = 12_000
_PREVIEW = 3000
_MEDIA = re.compile(r"^[ \t>*-]*`?MEDIA:[ \t]*([~/][^\n`]*?)`?[ \t]*$", re.M)


def split_media(text: str) -> tuple[str, list[Path]]:
    files = [Path(match).expanduser() for match in _MEDIA.findall(text)]
    return re.sub(r"\n{3,}", "\n\n", _MEDIA.sub("", text)).strip(), files


def duration(seconds: int) -> str:
    return f"{seconds // 60} min {seconds % 60:02d}" if seconds >= 60 else f"{seconds}s"


class Delivery:
    def __init__(self, telegram: Telegram, config: Config, paths: Paths, state: State) -> None:
        self._telegram = telegram
        self._config = config
        self._paths = paths
        self._state = state
        self._ready = asyncio.Event()

    def pending(self, identifier: str) -> bool:
        return any(answer.id == identifier for answer in self._state.outbox)

    def answer(self, topic: int, text: str, footer: str = "", reply_to: int | None = None,
               spoken: bool = False, hint: str = "") -> str:
        body, files = split_media(text)
        shown = body
        if len(body) > _LONG_ANSWER:
            full = self._paths.out / f"answer-{time.time_ns()}.md"
            full.write_text(body, encoding="utf-8")
            files.append(full)
            shown = f"{body[:_PREVIEW]}\n\n[…the whole answer is in the attached file]"
        if not shown and not files:
            shown = "(empty answer)"
        if footer and self._config.footer:
            shown = f"{shown}\n\n— {footer}".strip()
        answer = Answer(topic, markdown.split(shown), [str(p) for p in files], reply_to, body if spoken else "",
                        hint=hint)
        self._state.outbox.append(answer)
        self._state.save()
        self._ready.set()
        return answer.id

    async def loop(self) -> None:
        while True:
            self._ready.clear()
            for answer in list(self._state.outbox):
                try:
                    await self._send(answer)
                except TelegramError as error:
                    logger.warning("answer not delivered, will retry: %s", error)
                else:
                    self._state.outbox.remove(answer)
                    self._state.save()
            try:
                async with asyncio.timeout(RETRY_S if self._state.outbox else None):
                    await self._ready.wait()
            except TimeoutError:
                continue

    async def _send(self, answer: Answer) -> None:
        while answer.texts:
            try:
                await self._telegram.send(answer.topic, answer.texts[0], answer.reply_to)
            except Refused as error:
                self._warn(answer, f"Message not sent: {error}")
            answer.texts.pop(0)
            answer.reply_to = None
            self._state.save()
        while answer.files:
            file = Path(answer.files[0])
            try:
                if not file.is_file():
                    raise Refused(f"{file} does not exist")
                await self._telegram.send_file(answer.topic, file)
            except (Refused, OSError) as error:
                self._warn(answer, f"File not sent: {error}")
            answer.files.pop(0)
            self._state.save()
        if answer.speech:
            audio = await voice.speak(answer.speech, self._config.voice.name, self._paths.out)
            answer.audio = str(audio) if audio else ""
            answer.speech = ""
            self._state.save()
        if answer.audio:
            try:
                await self._telegram.send_file(answer.topic, Path(answer.audio), voice=True)
            except (Refused, OSError) as error:
                self._warn(answer, f"Voice not sent: {error}")
            answer.audio = ""
            self._state.save()
        if answer.hint:
            try:
                await self._telegram.send(answer.topic, answer.hint)
            except Refused as error:
                logger.warning("first-use hint refused: %s", error)

    def _warn(self, answer: Answer, problem: str) -> None:
        logger.warning("%s", problem)
        if not answer.texts or not answer.texts[0].startswith("⚠️ Message not sent:"):
            self.answer(answer.topic, f"⚠️ {problem}")

    async def file(self, topic: int, file: Path) -> str:
        """Send one file. A failure is told to the user, and returned."""
        try:
            if not file.is_file():
                raise TelegramError(f"{file} does not exist")
            await self._telegram.send_file(topic, file)
        except (TelegramError, OSError) as error:
            await self._telegram.send(topic, f"⚠️ File not sent: {error}")
            return str(error)
        return ""
