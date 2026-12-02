from __future__ import annotations

from datetime import date

import pytest

from core.hours import HoursFormat
from services.validation import (
    AllocationLine,
    DayRecord,
    expected_for_day,
    has_errors,
    summarize_month,
    validate_day,
    validate_month,
)

A = "Project - ACHIEVE (Palladium)"
B = "Project - PAS MIS - Design & Implementation"
VALID = {A, B}
MON = date(2026, 3, 2)
SAT = date(2026, 3, 7)


def day(lines, *, d=MON, day_type="workday", expected=470, status="needs_review", desc=None):
    return DayRecord(d, day_type, expected, [AllocationLine(p, m) for p, m in lines], status, exception_description=desc)


def codes(issues):
    return {i.code for i in issues if i.severity == "error"}


def check(record, xero=VALID, hours=HoursFormat()):
    return validate_day(record, valid_projects=VALID, xero_projects=xero, hours=hours)


def test_exact_470_is_valid():
    issues = check(day([(A, 300), (B, 170)]))
    assert not has_errors(issues)


@pytest.mark.parametrize("minutes, expected_text", [(469, "short of"), (471, "over")])
def test_total_mismatch_flagged(minutes, expected_text):
    issues = check(day([(A, minutes)]))
    assert "total_mismatch" in codes(issues)
    assert any(expected_text in i.message for i in issues)


def test_empty_workday_is_flagged_not_filled():
    assert "total_mismatch" in codes(check(day([])))


def test_negative_float_bool_and_unconfirmed():
    assert "negative" in codes(check(day([(A, -10), (B, 480)])))
    assert "non_integer" in codes(check(day([(A, 470.0)])))
    assert "non_integer" in codes(check(day([(A, True)])))
    assert "unconfirmed" in codes(check(day([(A, None)])))


def test_duplicate_project_in_day():
    assert "duplicate_project" in codes(check(day([(A, 235), (A, 235)])))


def test_unknown_and_unverified_projects():
    assert "unknown_project" in codes(check(day([("Made up", 470)])))
    assert "not_in_xero" in codes(check(day([(A, 470)]), xero={B}))
    warnings = {i.code for i in check(day([(A, 470)]), xero=None)}
    assert "xero_unverified" in warnings


def test_weekend_rules():
    assert not has_errors(check(day([], d=SAT, day_type="weekend", expected=0)))
    assert "weekend_allocation" in codes(check(day([(A, 60)], d=SAT, day_type="weekend", expected=0)))


def test_leave_and_reduced_day_exceptions():
    leave = day([], day_type="exception", expected=0, desc="Annual leave approved")
    assert not has_errors(check(leave))
    reduced = day([(A, 240)], day_type="exception", expected=240, desc="Half day agreed with manager")
    assert not has_errors(check(reduced))
    undocumented = day([], day_type="exception", expected=0, desc="")
    assert "undocumented_exception" in codes(check(undocumented))


def test_rounding_drift_detected_for_per_entry():
    per_entry = HoursFormat("decimal", 2, "per_entry")
    assert "rounding_drift" in codes(check(day([(A, 235), (B, 235)]), hours=per_entry))
    balanced = HoursFormat("decimal", 2, "balance_daily")
    assert not has_errors(check(day([(A, 235), (B, 235)]), hours=balanced))


def test_expected_for_day():
    assert expected_for_day(MON, None) == ("workday", 470)
    assert expected_for_day(SAT, None) == ("weekend", 0)
    assert expected_for_day(MON, {"expected_minutes": 0}) == ("exception", 0)


def test_month_duplicate_date_and_summary():
    d1 = day([(A, 470)], status="approved")
    d2 = day([(A, 470)], status="approved")
    per_day, month_issues = validate_month([d1, d2], valid_projects=VALID, xero_projects=VALID, hours=HoursFormat())
    assert {i.code for i in month_issues} == {"duplicate_date"}
    summary = summarize_month([d1, d2], per_day, month_issues)
    assert not summary.ready_for_xero


def test_summary_ready_when_all_days_approved():
    days = [
        day([(A, 300), (B, 170)], status="approved"),
        day([], d=SAT, day_type="weekend", expected=0),
        day([], d=date(2026, 3, 3), day_type="exception", expected=0, status="approved", desc="Public holiday"),
    ]
    per_day, month_issues = validate_month(days, valid_projects=VALID, xero_projects=VALID, hours=HoursFormat())
    summary = summarize_month(days, per_day, month_issues)
    assert summary.ready_for_xero
    assert summary.totals_by_project == {A: 300, B: 170}
    assert summary.exception_days == 1
    assert summary.total_minutes == 470
