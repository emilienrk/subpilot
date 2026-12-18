"""Subscription limits and context windows in Telegram."""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .backends import Backend

logger = logging.getLogger(__name__)


@dataclass
class Window:
    label: str
    used: float
    reset: float | str | None = None


def _reset_time(reset: float | str | None, tz: ZoneInfo) -> str:
    if not reset:
        return ""
    try:
        if isinstance(reset, str) and not reset.isdigit():
            date = datetime.fromisoformat(reset).astimezone(tz)
        else:
            stamp = float(reset)
            date = datetime.fromtimestamp(stamp / 1000 if stamp > 1e11 else stamp, tz)
    except (ValueError, TypeError, OSError, OverflowError):
        logger.warning("Invalid quota reset time")
        return ""
    return date.strftime("%a %d %b %H:%M")


def meter(percent: float) -> str:
    filled = min(10, round(percent / 10))
    return f"`{'█' * filled}{'░' * (10 - filled)} {percent:3.0f}%`"


@dataclass
class Context:
    model: str = ""
    tokens: int | None = None
    limit: int | None = None
    estimated: bool = False

    def describe(self) -> str:
        if self.tokens is None:
            return "Occupancy unavailable"
        note = " · estimate" if self.estimated else ""
        if not self.limit:
            return f"{self.tokens:,} tokens{note}\nWindow size unavailable"
        progress = meter(100 * self.tokens / self.limit)
        free = max(0, self.limit - self.tokens)
        return f"{progress}{note}\n{self.tokens:,} / {self.limit:,} tokens · {free:,} free"


def count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


async def quota(agent: "Backend", reported: Any, *, compact: bool = False) -> str:
    reported = reported if isinstance(reported, dict) else {}
    try:
        windows = await agent.usage(reported)
        if any(not 0 <= window.used <= 100 for window in windows):
            raise ValueError("invalid quota percentage")
    except (OSError, TimeoutError, ValueError, OverflowError, TypeError, AttributeError, KeyError):
        logger.warning("Cannot read %s quota", agent.name, exc_info=True)
        windows = []
    lines = []
    for window in windows:
        reset = _reset_time(window.reset, agent.config.tz)
        if compact:
            line = f"{window.label} {100 - window.used:.0f}% left" + (f" (reset {reset})" if reset else "")
        else:
            line = f"{window.label}  {meter(window.used)}" + (f"\n↻ {reset}" if reset else "")
        lines.append(line)
    text = "\n".join(lines)
    if reported and not text:
        text = str(reported.get("status") or "")
        if text and (reset := _reset_time(reported.get("resetsAt"), agent.config.tz)):
            text += f" (reset {reset})"
    if compact:
        return text
    title = f"{agent.mark} **{agent.label}**"
    if reported:
        title += " · last report"
        if stamp := reported.get("observed_at"):
            title += f" {datetime.fromtimestamp(stamp, agent.config.tz):%d %b %H:%M}"
    return f"{title}\n{text or 'Quota unavailable'}"
