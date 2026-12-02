from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from core.hours import (
    HoursFormat,
    balance_to_daily_total,
    is_exact_in_decimal,
    minutes_to_decimal_hours,
    minutes_to_hhmm,
)
from core.timeutils import (
    format_minutes,
    get_zone,
    is_weekend,
    local_date,
    local_day_bounds,
    month_bounds,
    parse_iso_datetime,
    require_int_minutes,
    to_local,
    week_ending_for,
    weekly_segments,
)

DILI = get_zone("Asia/Dili")


class TestMinuteConversion:
    def test_full_day_is_470_minutes_and_7_83_hours(self):
        assert minutes_to_decimal_hours(470, 2) == Decimal("7.83")
        assert minutes_to_decimal_hours(470, 4) == Decimal("7.8333")
        assert minutes_to_hhmm(470) == "7:50"
        assert format_minutes(470) == "7h 50m"

    def test_exactness(self):
        assert not is_exact_in_decimal(470, 2)
        assert is_exact_in_decimal(480, 2)
        assert is_exact_in_decimal(3, 2)  # 0.05 h
        assert not is_exact_in_decimal(1, 2)

    def test_round_half_up(self):
        # 3 minutes = 0.05 h exactly; at one decimal place this is a tie -> 0.1
        assert minutes_to_decimal_hours(3, 1) == Decimal("0.1")
        assert minutes_to_decimal_hours(1, 2) == Decimal("0.02")  # 0.0166...
        assert minutes_to_decimal_hours(0, 2) == Decimal("0.00")

    @pytest.mark.parametrize("bad", [7.5, "470", True, None])
    def test_rejects_non_integer_minutes(self, bad):
        with pytest.raises(TypeError):
            minutes_to_decimal_hours(bad)  # type: ignore[arg-type]

    def test_rejects_negative(self):
        with pytest.raises(ValueError):
            require_int_minutes(-5)

    def test_balance_keeps_daily_total(self):
        # 235 + 235 = 470: naive rounding gives 3.92 + 3.92 = 7.84 (drift)
        naive = [minutes_to_decimal_hours(235), minutes_to_decimal_hours(235)]
        assert sum(naive) == Decimal("7.84")
        balanced = balance_to_daily_total([235, 235], 2)
        assert sum(balanced) == Decimal("7.83")
        assert sorted(balanced) == [Decimal("3.91"), Decimal("3.92")]

    def test_balance_three_way(self):
        values = balance_to_daily_total([157, 157, 156], 2)
        assert sum(values) == minutes_to_decimal_hours(470)

    def test_format_day_flags_adjustment(self):
        fmt = HoursFormat("decimal", 2, "balance_daily")
        out = fmt.format_day({"A": 235, "B": 235})
        assert {v.text for v in out.values()} == {"3.91", "3.92"}
        assert any(v.adjusted_for_daily_total for v in out.values())
        assert all(not v.exact for v in out.values())

    def test_per_entry_does_not_balance(self):
        fmt = HoursFormat("decimal", 2, "per_entry")
        out = fmt.format_day({"A": 235, "B": 235})
        assert [v.text for v in out.values()] == ["3.92", "3.92"]

    def test_parse_and_compare(self):
        fmt = HoursFormat()
        assert fmt.parse("7.83") == Decimal("7.83")
        assert fmt.parse("") is None
        assert fmt.parse("7:50") == Decimal(7) + Decimal(50) / 60
        assert fmt.values_equal("7.83", "7.830")
        assert not fmt.values_equal("7.83", "7.84")
        assert fmt.values_equal("0", "")
        with pytest.raises(ValueError):
            fmt.parse("abc")

    def test_input_format(self):
        fmt = HoursFormat("decimal", 2)
        assert fmt.validate_input_text("7.83")
        assert not fmt.validate_input_text("7.833")
        assert HoursFormat("hhmm").validate_input_text("7:50")
        assert HoursFormat("hhmm").format_minutes(470).text == "7:50"


class TestTimezones:
    def test_utc_evening_is_next_day_in_dili(self):
        utc = datetime(2026, 3, 1, 15, 30, tzinfo=UTC)
        assert local_date(utc, DILI) == date(2026, 3, 2)
        assert to_local(utc, DILI).hour == 0

    def test_parse_iso_and_reject_naive(self):
        assert parse_iso_datetime("2026-03-02T01:00:00Z").tzinfo is not None
        with pytest.raises(ValueError):
            parse_iso_datetime("2026-03-02T01:00:00")
        with pytest.raises(ValueError):
            to_local(datetime(2026, 3, 2), DILI)

    def test_day_and_month_bounds(self):
        start, end = local_day_bounds(date(2026, 3, 2), DILI)
        assert start.utcoffset().total_seconds() == 9 * 3600
        assert (end - start).days == 1
        m_start, m_end = month_bounds(2026, 2, DILI)
        assert m_start.date() == date(2026, 2, 1)
        assert m_end.date() == date(2026, 3, 1)

    def test_invalid_timezone_message(self):
        with pytest.raises(ValueError, match="IANA"):
            get_zone("Mars/Olympus")


class TestWeeks:
    def test_weekend(self):
        assert is_weekend(date(2026, 3, 7)) and is_weekend(date(2026, 3, 8))
        assert not is_weekend(date(2026, 3, 6))

    def test_week_ending_for(self):
        assert week_ending_for(date(2026, 3, 2), 6) == date(2026, 3, 8)
        assert week_ending_for(date(2026, 3, 8), 6) == date(2026, 3, 8)
        assert week_ending_for(date(2026, 3, 2), 4) == date(2026, 3, 6)

    def test_march_2026_partial_weeks(self):
        # 1 March 2026 is a Sunday: first week has a single day in the month.
        segments = weekly_segments(2026, 3, week_end_weekday=6)
        assert segments[0].week_ending == date(2026, 3, 1)
        assert segments[0].dates_in_month == (date(2026, 3, 1),)
        assert segments[0].is_partial
        assert segments[-1].week_ending == date(2026, 4, 5)
        assert segments[-1].dates_in_month == (date(2026, 3, 30), date(2026, 3, 31))
        assert sum(len(s.dates_in_month) for s in segments) == 31
        assert len(segments) == 6

    def test_february_non_leap(self):
        segments = weekly_segments(2026, 2, week_end_weekday=6)
        assert sum(len(s.dates_in_month) for s in segments) == 28
        assert all(len(s.all_dates) == 7 for s in segments)

    def test_month_crossing_year(self):
        segments = weekly_segments(2026, 12, week_end_weekday=6)
        assert segments[-1].week_ending == date(2027, 1, 3)
