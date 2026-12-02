"""Date, timezone, and integer-minute helpers.

All working time is represented internally as integer minutes. Conversion to
hours happens only when values are formatted for display or for Xero entry
(see :mod:`core.hours`).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Dili"
DEFAULT_WORKDAY_MINUTES = 470

WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def get_zone(name: str) -> ZoneInfo:
    """Return a ZoneInfo or raise ValueError with an actionable message."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"Unknown timezone '{name}'. Use an IANA name such as 'Asia/Dili'. "
            "If the name is correct, install the 'tzdata' package."
        ) from exc


def utcnow() -> datetime:
    return datetime.now(UTC)


def utcnow_iso() -> str:
    return utcnow().isoformat(timespec="seconds")


def parse_iso_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are rejected."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp '{value}' has no timezone offset")
    return parsed


def ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError("Naive datetimes are not allowed; attach a timezone first")
    return dt


def to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    return ensure_aware(dt).astimezone(tz)


def local_date(dt: datetime, tz: ZoneInfo) -> date:
    return to_local(dt, tz).date()


def local_day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return [start, end) of a local calendar day as aware datetimes."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return start, end


def month_dates(year: int, month: int) -> list[date]:
    days = calendar.monthrange(year, month)[1]
    return [date(year, month, d) for d in range(1, days + 1)]


def month_bounds(year: int, month: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return [start, end) of a month in the given timezone."""
    dates = month_dates(year, month)
    start, _ = local_day_bounds(dates[0], tz)
    _, end = local_day_bounds(dates[-1], tz)
    return start, end


def is_weekend(day: date) -> bool:
    return day.weekday() >= 5


def require_int_minutes(value: object, *, allow_negative: bool = False) -> int:
    """Return value as int minutes, rejecting floats, bools, and negatives."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"Minutes must be an integer, got {type(value).__name__}: {value!r}")
    if value < 0 and not allow_negative:
        raise ValueError(f"Minutes must not be negative, got {value}")
    return value


def format_minutes(minutes: int | None) -> str:
    """Human-readable duration such as '7h 50m'."""
    if minutes is None:
        return "—"
    sign = "-" if minutes < 0 else ""
    hours, mins = divmod(abs(minutes), 60)
    return f"{sign}{hours}h {mins:02d}m"


def weekday_name(day: date) -> str:
    return WEEKDAY_NAMES[day.weekday()]


@dataclass(frozen=True)
class WeekSegment:
    """A Xero-style week identified by its week-ending date.

    ``dates_in_month`` lists only the days of the week that fall inside the
    requested month, so partial first/last weeks are explicit.
    """

    week_start: date
    week_ending: date
    dates_in_month: tuple[date, ...]

    @property
    def all_dates(self) -> tuple[date, ...]:
        return tuple(self.week_start + timedelta(days=i) for i in range(7))

    @property
    def is_partial(self) -> bool:
        return len(self.dates_in_month) < 7


def week_ending_for(day: date, week_end_weekday: int) -> date:
    """Return the week-ending date (on ``week_end_weekday``, Monday=0) for a day."""
    if not 0 <= week_end_weekday <= 6:
        raise ValueError("week_end_weekday must be between 0 (Monday) and 6 (Sunday)")
    return day + timedelta(days=(week_end_weekday - day.weekday()) % 7)


def weekly_segments(year: int, month: int, week_end_weekday: int = 6) -> list[WeekSegment]:
    """Split a month into week segments by week-ending date.

    This is only a planning aid: the dates actually shown by Xero are
    discovered from the page and take precedence.
    """
    segments: dict[date, list[date]] = {}
    for day in month_dates(year, month):
        segments.setdefault(week_ending_for(day, week_end_weekday), []).append(day)
    return [
        WeekSegment(week_start=ending - timedelta(days=6), week_ending=ending, dates_in_month=tuple(days))
        for ending, days in sorted(segments.items())
    ]
