"""Sends an agent's answer: text, files named by MEDIA: lines, and voice."""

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

    def answer(self, topic: int, text: str, reply_to: int | None = None, spoken: bool = False,
               hint: str = "", turn: str = "", silent: bool = False) -> str:
        body, files = split_media(text)
        shown = body
        if len(body) > _LONG_ANSWER:
            full = self._paths.out / f"answer-{time.time_ns()}.md"
            full.write_text(body, encoding="utf-8")
            files.append(full)
            shown = f"{body[:_PREVIEW]}\n\n[…the whole answer is in the attached file]"
        if not shown and not files:
            shown = "(empty answer)"
        rich = markdown.needs_rich(shown)
        answer = Answer(topic, [shown] if rich else markdown.split(shown), [str(p) for p in files], reply_to,
                        body if spoken else "", hint=hint, turn=turn, silent=silent, rich=rich)
        self._state.outbox.append(answer)
        self._state.save()
        self._ready.set()
        return answer.id

    def cancel(self, turns: set[str]) -> None:
        """Send nothing more of the answers of these turns."""
        for answer in self._state.outbox:
            if answer.turn in turns:  # emptied and not removed: the loop may be sending it
                answer.texts, answer.files, answer.speech, answer.audio, answer.hint = [], [], "", "", ""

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
            send = self._telegram.send_rich if answer.rich else self._telegram.send
            try:
                self._state.track(answer.turn, await send(answer.topic, answer.texts[0], answer.reply_to,
                                                          silent=answer.silent))
            except Refused as error:
                if answer.rich:
                    logger.info("rich message refused, sent as plain ones: %s", error)
                    answer.rich, answer.texts = False, markdown.split("".join(answer.texts))
                    continue
                self._warn(answer, f"Message not sent: {error}")
            del answer.texts[:1]
            answer.reply_to = None
            self._state.save()
        while answer.files:
            file = Path(answer.files[0])
            try:
                if not file.is_file():
                    raise Refused(f"{file} does not exist")
                self._state.track(answer.turn, await self._telegram.send_file(answer.topic, file, silent=answer.silent))
            except (Refused, OSError) as error:
                self._warn(answer, f"File not sent: {error}")
            del answer.files[:1]
            self._state.save()
        if answer.speech:
            audio = await voice.speak(answer.speech, self._config.voice.name, self._paths.out)
            answer.audio = str(audio) if audio else ""
            answer.speech = ""
            self._state.save()
        if answer.audio:
            try:
                self._state.track(answer.turn, await self._telegram.send_file(answer.topic, Path(answer.audio),
                                                                              voice=True, silent=answer.silent))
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

    async def file(self, topic: int, file: Path, turn: str) -> str:
        """Send one file. A failure is told to the user, and returned."""
        try:
            if not file.is_file():
                raise TelegramError(f"{file} does not exist")
            self._state.track(turn, await self._telegram.send_file(topic, file))
        except (TelegramError, OSError) as error:
            await self._telegram.send(topic, f"⚠️ File not sent: {error}")
            return str(error)
        return ""
