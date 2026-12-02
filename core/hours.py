"""Conversion between integer minutes and the hour format typed into Xero.

The Xero Employee Portal input format has not been verified against the live
page by this code. The format is therefore configurable:

* ``decimal`` (default): decimal hours with ``decimal_places`` places, e.g.
  470 minutes -> ``7.83`` at two places. 470 minutes is *not* exactly
  representable in two decimal places (7.8333...), so every conversion reports
  whether it is exact.
* ``hhmm``: ``7:50``. Only use this if discovery confirms Xero accepts it.

Rounding uses ROUND_HALF_UP on exact Decimal arithmetic. No floats are used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal

from core.timeutils import require_int_minutes

HoursMode = Literal["decimal", "hhmm"]
RoundingStrategy = Literal["balance_daily", "per_entry"]

_HHMM_RE = re.compile(r"^\s*(\d+):([0-5]\d)\s*$")


def quantum(places: int) -> Decimal:
    return Decimal(1).scaleb(-places)


def minutes_to_decimal_hours(minutes: int, places: int = 2) -> Decimal:
    """Convert integer minutes to decimal hours, rounded half-up."""
    require_int_minutes(minutes)
    return (Decimal(minutes) / Decimal(60)).quantize(quantum(places), rounding=ROUND_HALF_UP)


def exact_decimal_hours(minutes: int) -> Decimal:
    """Unrounded hours as a Decimal (for display of precision loss)."""
    require_int_minutes(minutes)
    return Decimal(minutes) / Decimal(60)


def is_exact_in_decimal(minutes: int, places: int = 2) -> bool:
    """True when ``minutes`` converts to decimal hours without rounding."""
    require_int_minutes(minutes)
    return (minutes * 10**places) % 60 == 0


def decimal_hours_to_minutes(hours: Decimal) -> Decimal:
    """Exact minutes for a decimal-hour value (may be fractional)."""
    return hours * Decimal(60)


def minutes_to_hhmm(minutes: int) -> str:
    require_int_minutes(minutes)
    hours, mins = divmod(minutes, 60)
    return f"{hours}:{mins:02d}"


def balance_to_daily_total(minutes_list: list[int], places: int = 2) -> list[Decimal]:
    """Round each entry so the rounded entries sum to the rounded daily total.

    Uses the largest-remainder method: entries are first truncated, then the
    remaining quanta are given to the entries with the largest remainders.
    The integer minutes themselves are never changed; only their decimal
    representation is chosen so Xero's daily total matches.
    """
    for value in minutes_list:
        require_int_minutes(value)
    q = quantum(places)
    exact = [Decimal(m) / Decimal(60) for m in minutes_list]
    target = (Decimal(sum(minutes_list)) / Decimal(60)).quantize(q, rounding=ROUND_HALF_UP)
    floors = [value.quantize(q, rounding=ROUND_DOWN) for value in exact]
    remaining_quanta = int(((target - sum(floors, Decimal(0))) / q).to_integral_value())
    order = sorted(range(len(exact)), key=lambda i: (exact[i] - floors[i], -i), reverse=True)
    result = list(floors)
    for i in order[: max(remaining_quanta, 0)]:
        result[i] += q
    return result


@dataclass(frozen=True)
class EntryValue:
    """A single value prepared for typing into Xero."""

    minutes: int
    text: str
    exact: bool
    adjusted_for_daily_total: bool = False


@dataclass(frozen=True)
class HoursFormat:
    mode: HoursMode = "decimal"
    decimal_places: int = 2
    rounding_strategy: RoundingStrategy = "balance_daily"

    def format_minutes(self, minutes: int) -> EntryValue:
        require_int_minutes(minutes)
        if self.mode == "hhmm":
            return EntryValue(minutes=minutes, text=minutes_to_hhmm(minutes), exact=True)
        value = minutes_to_decimal_hours(minutes, self.decimal_places)
        return EntryValue(
            minutes=minutes,
            text=format(value, "f"),
            exact=is_exact_in_decimal(minutes, self.decimal_places),
        )

    def format_day(self, minutes_by_project: dict[str, int]) -> dict[str, EntryValue]:
        """Format all project entries for one day using the rounding strategy."""
        if self.mode == "hhmm" or self.rounding_strategy == "per_entry":
            return {name: self.format_minutes(m) for name, m in minutes_by_project.items()}
        names = list(minutes_by_project)
        minutes = [minutes_by_project[n] for n in names]
        balanced = balance_to_daily_total(minutes, self.decimal_places)
        out: dict[str, EntryValue] = {}
        for name, mins, value in zip(names, minutes, balanced, strict=True):
            naive = minutes_to_decimal_hours(mins, self.decimal_places)
            out[name] = EntryValue(
                minutes=mins,
                text=format(value, "f"),
                exact=is_exact_in_decimal(mins, self.decimal_places),
                adjusted_for_daily_total=value != naive,
            )
        return out

    def daily_total_text(self, total_minutes: int) -> str:
        return self.format_minutes(total_minutes).text

    def parse(self, text: str | None) -> Decimal | None:
        """Parse a value read from Xero into Decimal *hours*. Blank -> None."""
        if text is None:
            return None
        cleaned = text.strip().replace(",", "")
        if cleaned in {"", "-", "—"}:
            return None
        match = _HHMM_RE.match(cleaned)
        if match:
            return Decimal(int(match.group(1))) + Decimal(int(match.group(2))) / Decimal(60)
        try:
            return Decimal(cleaned)
        except InvalidOperation as exc:
            raise ValueError(f"Unrecognised hours value: {text!r}") from exc

    def is_blank_or_zero(self, text: str | None) -> bool:
        value = self.parse(text)
        return value is None or value == 0

    def values_equal(self, planned_text: str, read_text: str | None) -> bool:
        planned = self.parse(planned_text) or Decimal(0)
        read = self.parse(read_text) or Decimal(0)
        if self.mode == "hhmm":
            return planned == read
        q = quantum(self.decimal_places)
        return planned.quantize(q, rounding=ROUND_HALF_UP) == read.quantize(q, rounding=ROUND_HALF_UP)

    def validate_input_text(self, text: str) -> bool:
        """True if text is in the configured input format."""
        if self.mode == "hhmm":
            return bool(_HHMM_RE.match(text))
        pattern = rf"^\d+(\.\d{{1,{self.decimal_places}}})?$" if self.decimal_places else r"^\d+$"
        return bool(re.match(pattern, text))
