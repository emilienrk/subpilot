"""Sends an agent's answer: text, files named by MEDIA: lines, footer, and voice."""

import re
import time
from pathlib import Path

from . import voice
from .config import Config
from .paths import Paths
from .telegram import Telegram, TelegramError

SILENT = "[SILENT]"
_LONG_ANSWER = 12_000
_PREVIEW = 3000
_MEDIA = re.compile(r"^[ \t>*-]*`?MEDIA:[ \t]*([~/][^\n`]*?)`?[ \t]*$", re.M)


def split_media(text: str) -> tuple[str, list[Path]]:
    files = [Path(match).expanduser() for match in _MEDIA.findall(text)]
    return re.sub(r"\n{3,}", "\n\n", _MEDIA.sub("", text)).strip(), files


def duration(seconds: int) -> str:
    return f"{seconds // 60} min {seconds % 60:02d}" if seconds >= 60 else f"{seconds}s"


class Delivery:
    def __init__(self, telegram: Telegram, config: Config, paths: Paths) -> None:
        self._telegram = telegram
        self._config = config
        self._paths = paths

    async def answer(self, topic: int, text: str, footer: str = "", reply_to: int | None = None,
                     spoken: bool = False) -> None:
        body, files = split_media(text)
        shown = body
        if len(body) > _LONG_ANSWER:
            full = self._paths.out / f"answer-{time.time():.0f}.md"
            full.write_text(body, encoding="utf-8")
            files.append(full)
            shown = f"{body[:_PREVIEW]}\n\n[…the whole answer is in the attached file]"
        if not shown and not files:
            shown = "(empty answer)"
        if footer and self._config.footer:
            shown = f"{shown}\n\n— {footer}".strip()
        if shown:
            await self._telegram.send(topic, shown, reply_to)
        for file in files:
            await self.file(topic, file)
        if spoken and (audio := await voice.speak(body, self._config.voice.name, self._paths.out)):
            await self._telegram.send_file(topic, audio, reply_to, voice=True)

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
