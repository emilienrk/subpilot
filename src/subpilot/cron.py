"""Cron expressions: parsing, and the next run in a time zone, correct across daylight saving changes."""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

_ALIASES = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *",
            "@yearly": "0 0 1 1 *"}
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day", 1, 31), ("month", 1, 12), ("weekday", 0, 7))
_HORIZON_DAYS = 366 * 8  # 29 February can be 8 years away


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    every_hour: bool
    any_day: bool
    any_weekday: bool

    def _matches_day(self, day: datetime) -> bool:
        if day.month not in self.months:
            return False
        by_day, by_weekday = day.day in self.days, day.isoweekday() % 7 in self.weekdays
        # Cron's rule: when both fields are restricted, either one is enough.
        return by_day and by_weekday if self.any_day or self.any_weekday else by_day or by_weekday

    def next_after(self, after: datetime, tz: ZoneInfo) -> datetime:
        """The first run strictly after `after`, in UTC.

        A run whose local time is skipped by the clock change happens just after it. A local time that occurs
        twice runs once, unless the expression runs every hour."""
        folds = (0, 1) if self.every_hour else (0,)
        first_day = after.astimezone(tz).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        for offset in range(_HORIZON_DAYS):
            day = first_day + timedelta(days=offset)
            if not self._matches_day(day):
                continue
            runs = [datetime.combine(day, time(hour, minute), tz).replace(fold=fold).astimezone(UTC)
                    for hour in self.hours for minute in self.minutes for fold in folds]
            later = [run for run in runs if run > after]
            if later:
                return min(later)
        raise ValueError("this schedule never runs")


def parse(expression: str) -> Cron:
    """Raises ValueError with a readable message."""
    parts = _ALIASES.get(expression.strip().lower(), expression).lower().split()
    if len(parts) != 5:
        raise ValueError(f"{expression!r} is not a cron expression (5 fields: minute hour day month weekday)")
    sets = [_parse_field(part, *spec) for part, spec in zip(parts, _FIELDS, strict=True)]
    return Cron(sets[0], sets[1], sets[2], sets[3], frozenset(day % 7 for day in sets[4]),
                every_hour=parts[1].startswith("*"), any_day=parts[2].startswith("*"),
                any_weekday=parts[4].startswith("*"))


def _parse_field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for item in text.split(","):
        span, _, step_text = item.partition("/")
        start_text, dash, end_text = span.partition("-")
        try:
            step = int(step_text) if "/" in item else 1
            if span == "*":
                start, end = low, high
            else:
                start = _number(start_text, name)
                end = _number(end_text, name) if dash else high if "/" in item else start
                if name == "weekday" and end == 0 < start:
                    end = 7  # fri-sun
        except ValueError:
            raise ValueError(f"cannot read {item!r} in the {name} field") from None
        if step < 1 or not low <= start <= end <= high:
            raise ValueError(f"{item!r} is out of range in the {name} field ({low}-{high})")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _number(text: str, name: str) -> int:
    if name == "month" and text in _MONTHS:
        return _MONTHS.index(text) + 1
    if name == "weekday" and text in _DAYS:
        return _DAYS.index(text)
    return int(text)
