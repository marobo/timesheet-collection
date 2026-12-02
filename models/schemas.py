"""Validated data structures exchanged between collectors and services."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SourceType = Literal[
    "github_commit",
    "github_pull_request",
    "github_review",
    "github_issue",
    "github_issue_comment",
    "calendar_event",
]
Confidence = Literal["high", "medium", "low"]
ReviewStatus = Literal["pending", "accepted", "rejected"]
ExceptionType = Literal[
    "annual_leave",
    "sick_leave",
    "public_holiday",
    "reduced_day",
    "travel",
    "fieldwork",
    "weekend_work",
    "other",
]

EXCEPTION_LABELS: dict[str, str] = {
    "annual_leave": "Annual leave",
    "sick_leave": "Sick leave",
    "public_holiday": "Public holiday",
    "reduced_day": "Approved reduced working day",
    "travel": "Travel",
    "fieldwork": "Fieldwork",
    "weekend_work": "Approved weekend work",
    "other": "Other (manually confirmed)",
}

# Expected timesheet minutes for each exception type. ``None`` means the user
# must state the expected minutes explicitly.
EXCEPTION_DEFAULT_MINUTES: dict[str, int | None] = {
    "annual_leave": 0,
    "sick_leave": 0,
    "public_holiday": 0,
    "reduced_day": None,
    "travel": None,
    "fieldwork": None,
    "weekend_work": None,
    "other": None,
}


class EvidenceIn(BaseModel):
    """A single piece of activity evidence produced by a collector."""

    source_type: SourceType
    source_id: str = Field(min_length=1)
    dedupe_key: str = Field(min_length=1)
    organization: str | None = None
    repository: str | None = None
    calendar_id: str | None = None
    calendar_name: str | None = None
    occurred_at: datetime
    ended_at: datetime | None = None
    activity_date: date
    all_day: bool = False
    title: str
    description: str | None = None
    url: str | None = None
    response_status: str | None = None
    event_status: str | None = None
    transparency: str | None = None
    excluded_reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("occurred_at", "ended_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return value

    @field_validator("description")
    @classmethod
    def _truncate(cls, value: str | None) -> str | None:
        if value and len(value) > 2000:
            return value[:2000] + "…"
        return value

    @model_validator(mode="after")
    def _order(self) -> EvidenceIn:
        if self.ended_at is not None and self.ended_at < self.occurred_at:
            raise ValueError("ended_at is before occurred_at")
        return self

    @property
    def duration_minutes(self) -> int | None:
        if self.ended_at is None or self.all_day:
            return None
        return int((self.ended_at - self.occurred_at).total_seconds() // 60)


class WorkdayExceptionIn(BaseModel):
    work_date: date
    exception_type: ExceptionType
    expected_minutes: int | None = None
    description: str = Field(min_length=3)

    @model_validator(mode="after")
    def _expected(self) -> WorkdayExceptionIn:
        if self.expected_minutes is None:
            default = EXCEPTION_DEFAULT_MINUTES[self.exception_type]
            if default is None:
                raise ValueError(
                    f"Expected minutes must be stated explicitly for {EXCEPTION_LABELS[self.exception_type]}"
                )
            self.expected_minutes = default
        if isinstance(self.expected_minutes, bool) or self.expected_minutes < 0:
            raise ValueError("expected_minutes must be a non-negative integer")
        if self.expected_minutes > 24 * 60:
            raise ValueError("expected_minutes cannot exceed a day")
        return self
