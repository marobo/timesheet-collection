"""Daily and monthly validation of confirmed allocations.

Validation never changes data. It reports issues; errors block approval and
Xero entry, warnings are shown for the user's judgement.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from core.hours import HoursFormat
from core.timeutils import DEFAULT_WORKDAY_MINUTES, format_minutes, is_weekend

Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    severity: Severity
    message: str
    project: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "severity": self.severity, "message": self.message, "project": self.project}


@dataclass
class AllocationLine:
    project: str
    minutes: Any  # user-confirmed minutes; validated to be int
    proposed_minutes: int | None = None


@dataclass
class DayRecord:
    work_date: date
    day_type: str  # workday | weekend | exception
    expected_minutes: int
    lines: list[AllocationLine] = field(default_factory=list)
    status: str = "needs_review"
    exception_type: str | None = None
    exception_description: str | None = None

    @property
    def requires_entry(self) -> bool:
        return self.expected_minutes > 0 or any(
            isinstance(line.minutes, int) and line.minutes > 0 for line in self.lines
        )


def expected_for_day(day: date, exception: dict[str, Any] | None, workday_minutes: int = DEFAULT_WORKDAY_MINUTES) -> tuple[str, int]:
    """Return (day_type, expected_minutes) for a date."""
    if exception is not None:
        return "exception", int(exception["expected_minutes"])
    if is_weekend(day):
        return "weekend", 0
    return "workday", workday_minutes


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_day(
    day: DayRecord,
    *,
    valid_projects: set[str],
    xero_projects: set[str] | None,
    hours: HoursFormat,
    workday_minutes: int = DEFAULT_WORKDAY_MINUTES,
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    add = issues.append

    if day.day_type == "workday" and day.expected_minutes != workday_minutes:
        add(ValidationIssue("expected_mismatch", "error",
                            f"Normal working day must expect {format_minutes(workday_minutes)}, found {format_minutes(day.expected_minutes)}."))
    if day.day_type == "exception" and not (day.exception_description or "").strip():
        add(ValidationIssue("undocumented_exception", "error", "Exception day has no description."))

    counts = Counter(line.project for line in day.lines)
    for project, count in counts.items():
        if count > 1:
            add(ValidationIssue("duplicate_project", "error", f"'{project}' appears {count} times on this day.", project))

    all_ints = True
    for line in day.lines:
        if line.minutes is None:
            all_ints = False
            add(ValidationIssue("unconfirmed", "error", f"Minutes for '{line.project}' have not been confirmed.", line.project))
            continue
        if not _is_int(line.minutes):
            all_ints = False
            add(ValidationIssue("non_integer", "error", f"Minutes for '{line.project}' must be a whole number, got {line.minutes!r}.", line.project))
            continue
        if line.minutes < 0:
            all_ints = False
            add(ValidationIssue("negative", "error", f"'{line.project}' has a negative allocation ({line.minutes}).", line.project))
            continue
        if line.minutes > 24 * 60:
            add(ValidationIssue("too_large", "error", f"'{line.project}' exceeds 24 hours.", line.project))
        if line.minutes == 0:
            add(ValidationIssue("zero_line", "warning", f"'{line.project}' has 0 minutes and will not be entered.", line.project))
        if line.project not in valid_projects:
            add(ValidationIssue("unknown_project", "error", f"'{line.project}' is not an active mapped project.", line.project))
        elif line.minutes > 0:
            if xero_projects is None:
                add(ValidationIssue("xero_unverified", "warning",
                                    f"'{line.project}' has not yet been confirmed as a Xero tracking category (run Inspect page).", line.project))
            elif line.project not in xero_projects:
                add(ValidationIssue("not_in_xero", "error",
                                    f"'{line.project}' was not found among the tracking categories displayed by Xero.", line.project))

    if all_ints:
        total = sum(line.minutes for line in day.lines)
        if day.day_type == "weekend" and total > 0:
            add(ValidationIssue("weekend_allocation", "error",
                                f"Weekend has {format_minutes(total)} allocated. Add an 'Approved weekend work' exception if this is intended."))
        elif total != day.expected_minutes:
            diff = total - day.expected_minutes
            direction = "over" if diff > 0 else "short of"
            add(ValidationIssue("total_mismatch", "error",
                                f"Total {format_minutes(total)} is {format_minutes(abs(diff))} {direction} the expected {format_minutes(day.expected_minutes)}."))
        issues.extend(_format_issues(day, hours))
    return issues


def _format_issues(day: DayRecord, hours: HoursFormat) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    entries = {line.project: line.minutes for line in day.lines if _is_int(line.minutes) and line.minutes > 0}
    if not entries or len(entries) != len([l for l in day.lines if _is_int(l.minutes) and l.minutes > 0]):
        return issues
    formatted = hours.format_day(entries)
    for project, value in formatted.items():
        if not hours.validate_input_text(value.text):
            issues.append(ValidationIssue("format", "error", f"'{value.text}' is not a valid Xero hours value.", project))
        if not value.exact:
            issues.append(ValidationIssue("rounded", "warning",
                                          f"{format_minutes(value.minutes)} cannot be entered exactly; it will be entered as {value.text} hours.", project))
        if value.adjusted_for_daily_total:
            issues.append(ValidationIssue("rounding_balanced", "warning",
                                          f"Rounded to {value.text} so the day's entries sum to the rounded daily total.", project))
    entered_total = sum((hours.parse(v.text) or Decimal(0) for v in formatted.values()), Decimal(0))
    expected_total = hours.parse(hours.daily_total_text(sum(entries.values()))) or Decimal(0)
    if entered_total != expected_total:
        issues.append(ValidationIssue("rounding_drift", "error",
                                      f"Entered values sum to {entered_total} h but the day total is {expected_total} h. "
                                      "Adjust minutes or use XERO_ROUNDING_STRATEGY=balance_daily."))
    return issues


def has_errors(issues: list[ValidationIssue]) -> bool:
    return any(issue.severity == "error" for issue in issues)


def validate_month(
    days: list[DayRecord],
    *,
    valid_projects: set[str],
    xero_projects: set[str] | None,
    hours: HoursFormat,
    workday_minutes: int = DEFAULT_WORKDAY_MINUTES,
) -> tuple[dict[date, list[ValidationIssue]], list[ValidationIssue]]:
    """Validate every day; also check no date is assigned twice."""
    per_day: dict[date, list[ValidationIssue]] = {}
    month_issues: list[ValidationIssue] = []
    for work_date, count in Counter(d.work_date for d in days).items():
        if count > 1:
            month_issues.append(ValidationIssue("duplicate_date", "error", f"{work_date} is assigned {count} times."))
    for day in days:
        per_day.setdefault(day.work_date, []).extend(
            validate_day(day, valid_projects=valid_projects, xero_projects=xero_projects, hours=hours, workday_minutes=workday_minutes)
        )
    return per_day, month_issues


@dataclass
class MonthSummary:
    total_minutes: int
    totals_by_project: dict[str, int]
    totals_by_date: dict[date, int]
    validated_days: int
    awaiting_review_days: int
    exception_days: int
    error_days: int
    days_requiring_entry: int
    ready_for_xero: bool
    blocking_reasons: list[str]


def summarize_month(
    days: list[DayRecord], per_day: dict[date, list[ValidationIssue]], month_issues: list[ValidationIssue]
) -> MonthSummary:
    totals_by_project: Counter[str] = Counter()
    totals_by_date: dict[date, int] = {}
    validated = awaiting = exceptions = error_days = requiring = 0
    reasons: list[str] = [i.message for i in month_issues if i.severity == "error"]
    for day in days:
        day_total = sum(line.minutes for line in day.lines if _is_int(line.minutes) and line.minutes > 0)
        totals_by_date[day.work_date] = day_total
        for line in day.lines:
            if _is_int(line.minutes) and line.minutes > 0:
                totals_by_project[line.project] += line.minutes
        if day.day_type == "exception":
            exceptions += 1
        errors = has_errors(per_day.get(day.work_date, []))
        if errors:
            error_days += 1
        if not day.requires_entry and not day.lines:
            continue
        requiring += 1
        if day.status == "approved" and not errors:
            validated += 1
        else:
            awaiting += 1
            reasons.append(f"{day.work_date.isoformat()}: {'has validation errors' if errors else 'not approved'}")
    ready = requiring > 0 and awaiting == 0 and not month_issues
    if requiring == 0:
        reasons.append("No days require entry.")
    return MonthSummary(
        total_minutes=sum(totals_by_project.values()),
        totals_by_project=dict(sorted(totals_by_project.items())),
        totals_by_date=totals_by_date,
        validated_days=validated,
        awaiting_review_days=awaiting,
        exception_days=exceptions,
        error_days=error_days,
        days_requiring_entry=requiring,
        ready_for_xero=ready,
        blocking_reasons=reasons,
    )
