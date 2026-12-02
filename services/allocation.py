"""Evidence-based allocation proposals and user-confirmed daily allocations.

Two values are kept strictly separate for every project/day:

* ``proposed_minutes`` — what the engine can defend from evidence. It is
  only set from (a) scheduled calendar time that is clearly attributable to
  one project, and optionally (b) the remainder of the day when exactly one
  project has any evidence that day and nothing is unattributed. It is never
  derived from counts of commits, pull requests, events, or lines of code.
  When duration is uncertain it is ``None``.
* ``confirmed_minutes`` — what the user has confirmed. Only confirmed values
  are validated, approved, and eligible for Xero entry.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from core.hours import HoursFormat
from core.mapping import UNMAPPED
from core.timeutils import format_minutes, local_day_bounds, month_dates, require_int_minutes, utcnow_iso
from models.database import Database, dumps
from models.schemas import WorkdayExceptionIn
from services.evidence import evidence_interval, list_evidence, usable_for_inference
from services.projects import discovered_xero_names, list_projects
from services.validation import (
    AllocationLine,
    DayRecord,
    ValidationIssue,
    expected_for_day,
    has_errors,
    validate_day,
)

CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}
CONFIRMED_RESPONSES = {"accepted", "organizer", "owner"}

SOURCE_LABELS = {
    "github_commit": "commit",
    "github_pull_request": "PR event",
    "github_review": "review",
    "github_issue": "issue",
    "github_issue_comment": "issue comment",
    "calendar_event": "calendar event",
}


def _min_conf(*levels: str) -> str:
    return min(levels, key=lambda lvl: CONFIDENCE_ORDER[lvl])


def _downgrade(level: str) -> str:
    return {"high": "medium", "medium": "low", "low": "low"}[level]


@dataclass(frozen=True)
class AllocationPolicy:
    use_calendar_durations: bool = True
    remainder_to_single_project: bool = True


@dataclass
class ProjectProposal:
    project: str
    proposed_minutes: int | None
    confidence: str
    basis: str
    evidence_ids: list[int] = field(default_factory=list)
    evidence_summary: str = ""


@dataclass
class DayProposal:
    work_date: date
    day_type: str
    expected_minutes: int
    projects: list[ProjectProposal]
    notes: list[str]
    contested_minutes: int = 0
    calendar_minutes: int = 0


def _summary(rows: list[dict[str, Any]], calendar_minutes: int | None = None) -> str:
    counts = Counter(SOURCE_LABELS.get(r["source_type"], r["source_type"]) for r in rows)
    parts = [f"{n} {label}{'s' if n != 1 else ''}" for label, n in sorted(counts.items())]
    repos = sorted({r["repository"] for r in rows if r.get("repository")})
    text = ", ".join(parts)
    if repos:
        text += f" in {', '.join(repos)}"
    if calendar_minutes:
        text += f"; {format_minutes(calendar_minutes)} scheduled"
    return text


def _clip(interval: tuple[datetime, datetime], start: datetime, end: datetime) -> tuple[datetime, datetime] | None:
    s, e = max(interval[0], start), min(interval[1], end)
    return (s, e) if e > s else None


def propose_day(
    work_date: date,
    evidence: list[dict[str, Any]],
    *,
    tz: ZoneInfo,
    day_type: str,
    expected_minutes: int,
    policy: AllocationPolicy = AllocationPolicy(),
) -> DayProposal:
    """Build a proposal for one day from evidence rows (see module docstring)."""
    notes: list[str] = []
    usable = [r for r in evidence if usable_for_inference(r)]
    excluded = [r for r in evidence if not usable_for_inference(r)]
    if excluded:
        reasons = Counter(r.get("excluded_reason") or ("duplicate" if r.get("duplicate_of") else "rejected") for r in excluded)
        notes.append("Ignored for inference: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(reasons.items())))

    def project_of(row: dict[str, Any]) -> str | None:
        name = row.get("project_name")
        return None if not name or name == UNMAPPED else name

    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unattributed = [r for r in usable if project_of(r) is None]
    for row in usable:
        if (name := project_of(row)) is not None:
            by_project[name].append(row)

    if unattributed:
        notes.append(
            f"{len(unattributed)} unmapped or ambiguous record(s) this day — classify them on the Evidence page."
        )

    if expected_minutes == 0:
        if usable:
            notes.append(
                f"Activity recorded on a non-working day ({day_type}): {', '.join(sorted(by_project)) or 'unclassified'}. "
                "Nothing is proposed; add an exception if this time should be claimed."
            )
        return DayProposal(work_date, day_type, expected_minutes, [], notes)

    # --- calendar time, sweeping elementary segments so overlaps count once
    day_start, day_end = local_day_bounds(work_date, tz)
    segments: list[tuple[datetime, datetime, str | None, int, dict[str, Any]]] = []
    for row in usable:
        if row["source_type"] != "calendar_event":
            continue
        interval = evidence_interval(row)
        clipped = _clip(interval, day_start, day_end) if interval else None
        if clipped:
            segments.append((clipped[0], clipped[1], project_of(row), row["id"], row))
    project_seconds: Counter[str] = Counter()
    contested_seconds = 0
    unattributed_seconds = 0
    overlapping_seconds = 0
    points = sorted({p for s in segments for p in (s[0], s[1])})
    for a, b in zip(points, points[1:], strict=False):
        active = [s for s in segments if s[0] <= a and s[1] >= b]
        if not active:
            continue
        seconds = int((b - a).total_seconds())
        if len(active) > 1:
            overlapping_seconds += seconds
        labels = {s[2] for s in active}
        if len(labels) == 1:
            label = next(iter(labels))
            if label is None:
                unattributed_seconds += seconds
            else:
                project_seconds[label] += seconds
        else:
            contested_seconds += seconds
    calendar_minutes = {p: s // 60 for p, s in project_seconds.items()}
    contested = contested_seconds // 60
    unattributed_minutes = unattributed_seconds // 60
    if overlapping_seconds:
        notes.append(f"Overlapping calendar events: {format_minutes(overlapping_seconds // 60)} of overlap counted once.")
    if contested:
        notes.append(
            f"{format_minutes(contested)} of overlapping events belong to different projects (or are unclassified); not allocated."
        )
    if unattributed_minutes:
        notes.append(f"{format_minutes(unattributed_minutes)} of scheduled time is in unclassified events; not allocated.")

    proposals: dict[str, ProjectProposal] = {}
    for project, rows in sorted(by_project.items()):
        cal_rows = [r for r in rows if r["source_type"] == "calendar_event"]
        minutes = calendar_minutes.get(project, 0) if policy.use_calendar_durations else 0
        if minutes:
            level = "high" if all(r.get("response_status") in CONFIRMED_RESPONSES for r in cal_rows) else "medium"
            if any(r.get("confidence") == "low" for r in cal_rows):
                level = _downgrade(level)
            proposals[project] = ProjectProposal(
                project,
                minutes,
                level,
                "Scheduled calendar time (an estimate; not proof of attendance or duration)",
                [r["id"] for r in rows],
                _summary(rows, minutes),
            )
        else:
            proposals[project] = ProjectProposal(
                project,
                None,
                "low",
                "Activity evidence only; duration unknown — confirm manually",
                [r["id"] for r in rows],
                _summary(rows),
            )

    assigned = sum(p.proposed_minutes or 0 for p in proposals.values())
    remaining = expected_minutes - assigned - contested - unattributed_minutes
    total_calendar = assigned + contested + unattributed_minutes
    if total_calendar > expected_minutes:
        notes.append(
            f"Scheduled time ({format_minutes(total_calendar)}) exceeds the expected {format_minutes(expected_minutes)}; review required."
        )
    if remaining > 0:
        if (
            policy.remainder_to_single_project
            and len(proposals) == 1
            and not unattributed
            and contested == 0
        ):
            only = next(iter(proposals.values()))
            only.proposed_minutes = (only.proposed_minutes or 0) + remaining
            only.confidence = _min_conf(only.confidence if only.proposed_minutes != remaining else "medium", "medium")
            only.basis += f"; remaining {format_minutes(remaining)} proposed because this is the only project with evidence today"
        elif proposals:
            notes.append(
                f"{format_minutes(remaining)} not allocated: evidence spans {len(proposals)} project(s) "
                "and cannot be split defensibly — enter minutes manually."
            )
        else:
            notes.append("No attributable evidence for this working day — enter allocations manually or mark an exception.")

    return DayProposal(
        work_date,
        day_type,
        expected_minutes,
        list(proposals.values()),
        notes,
        contested_minutes=contested,
        calendar_minutes=total_calendar,
    )


def approval_hash(work_date: date, day_type: str, expected: int, lines: list[tuple[str, int | None]]) -> str:
    payload = json.dumps(
        {"date": work_date.isoformat(), "day_type": day_type, "expected": expected, "lines": sorted(lines)},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


class ApprovalError(Exception):
    def __init__(self, issues: list[ValidationIssue]) -> None:
        super().__init__("; ".join(i.message for i in issues if i.severity == "error"))
        self.issues = issues


@dataclass
class GenerationResult:
    days: int = 0
    skipped_approved: list[date] = field(default_factory=list)


class AllocationService:
    def __init__(
        self,
        db: Database,
        *,
        tz: ZoneInfo,
        hours: HoursFormat,
        workday_minutes: int,
        policy: AllocationPolicy = AllocationPolicy(),
    ) -> None:
        self.db = db
        self.tz = tz
        self.hours = hours
        self.workday_minutes = workday_minutes
        self.policy = policy

    # -- lookups ------------------------------------------------------------
    def _project_ids(self) -> dict[str, int]:
        return {p["xero_name"]: p["id"] for p in list_projects(self.db, active_only=False)}

    def active_project_names(self) -> set[str]:
        return {p["xero_name"] for p in list_projects(self.db, active_only=True)}

    def exception_for(self, work_date: date) -> dict[str, Any] | None:
        return self.db.query_one("SELECT * FROM workday_exceptions WHERE work_date = ?", (work_date.isoformat(),))

    def list_exceptions(self, start: date, end: date) -> list[dict[str, Any]]:
        return self.db.query(
            "SELECT * FROM workday_exceptions WHERE work_date BETWEEN ? AND ? ORDER BY work_date",
            (start.isoformat(), end.isoformat()),
        )

    def _get_day_row(self, conn: Any, work_date: date) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM daily_allocations WHERE work_date = ?", (work_date.isoformat(),)).fetchone()
        return dict(row) if row else None

    def _ensure_day(self, conn: Any, work_date: date) -> dict[str, Any]:
        row = self._get_day_row(conn, work_date)
        exc = conn.execute("SELECT * FROM workday_exceptions WHERE work_date = ?", (work_date.isoformat(),)).fetchone()
        day_type, expected = expected_for_day(work_date, dict(exc) if exc else None, self.workday_minutes)
        now = utcnow_iso()
        if row is None:
            conn.execute(
                "INSERT INTO daily_allocations(work_date, day_type, expected_minutes, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'needs_review', ?, ?)",
                (work_date.isoformat(), day_type, expected, now, now),
            )
            return self._get_day_row(conn, work_date)  # type: ignore[return-value]
        if (row["day_type"], row["expected_minutes"]) != (day_type, expected):
            if row["status"] == "approved":
                self._revoke(conn, row, "Day type or expected minutes changed")
            conn.execute(
                "UPDATE daily_allocations SET day_type = ?, expected_minutes = ?, updated_at = ? WHERE id = ?",
                (day_type, expected, now, row["id"]),
            )
            row = self._get_day_row(conn, work_date)
        return row  # type: ignore[return-value]

    def ensure_month(self, year: int, month: int) -> None:
        with self.db.connect() as conn:
            for day in month_dates(year, month):
                self._ensure_day(conn, day)

    # -- proposals ----------------------------------------------------------
    def _evidence_for_month(self, year: int, month: int) -> list[dict[str, Any]]:
        days = month_dates(year, month)
        return list_evidence(self.db, days[0] - timedelta(days=1), days[-1])

    def generate_month(self, year: int, month: int) -> GenerationResult:
        """(Re)build proposals. Confirmed values and approved days are untouched."""
        evidence = self._evidence_for_month(year, month)
        project_ids = self._project_ids()
        result = GenerationResult()
        with self.db.connect() as conn:
            for day in month_dates(year, month):
                day_row = self._ensure_day(conn, day)
                if day_row["status"] == "approved":
                    result.skipped_approved.append(day)
                    continue
                day_start, day_end = local_day_bounds(day, self.tz)
                rows = []
                for r in evidence:
                    if r["source_type"] == "calendar_event" and not r["all_day"]:
                        interval = evidence_interval(r)
                        if interval and _clip(interval, day_start, day_end):
                            rows.append(r)
                    elif r["activity_date"] == day.isoformat():
                        rows.append(r)
                proposal = propose_day(
                    day, rows, tz=self.tz, day_type=day_row["day_type"],
                    expected_minutes=day_row["expected_minutes"], policy=self.policy,
                )
                self._store_proposal(conn, day_row, proposal, project_ids)
                result.days += 1
            self.db.audit(conn, "daily_allocations", f"{year}-{month:02d}", "proposals_generated",
                          {"days": result.days, "skipped_approved": [d.isoformat() for d in result.skipped_approved]})
        return result

    def _store_proposal(self, conn: Any, day_row: dict[str, Any], proposal: DayProposal, project_ids: dict[str, int]) -> None:
        now = utcnow_iso()
        conn.execute(
            "UPDATE daily_allocations SET proposal_notes_json = ?, contested_minutes = ?, proposed_at = ?, updated_at = ? WHERE id = ?",
            (dumps(proposal.notes), proposal.contested_minutes, now, now, day_row["id"]),
        )
        existing = {
            r["project_id"]: dict(r)
            for r in conn.execute("SELECT * FROM project_allocations WHERE daily_allocation_id = ?", (day_row["id"],))
        }
        seen: set[int] = set()
        for p in proposal.projects:
            pid = project_ids.get(p.project)
            if pid is None:
                continue
            seen.add(pid)
            if pid in existing:
                conn.execute(
                    "UPDATE project_allocations SET proposed_minutes = ?, confidence = ?, basis = ?, evidence_ids_json = ?, "
                    "evidence_summary = ?, updated_at = ? WHERE id = ?",
                    (p.proposed_minutes, p.confidence, p.basis, dumps(p.evidence_ids), p.evidence_summary, now, existing[pid]["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO project_allocations(daily_allocation_id, project_id, proposed_minutes, origin, confidence, basis, "
                    "evidence_ids_json, evidence_summary, created_at, updated_at) VALUES (?, ?, ?, 'evidence', ?, ?, ?, ?, ?, ?)",
                    (day_row["id"], pid, p.proposed_minutes, p.confidence, p.basis, dumps(p.evidence_ids), p.evidence_summary, now, now),
                )
        for pid, row in existing.items():
            if pid in seen or row["origin"] == "manual":
                continue
            if row["confirmed_minutes"] is None:
                conn.execute("DELETE FROM project_allocations WHERE id = ?", (row["id"],))
            else:
                conn.execute(
                    "UPDATE project_allocations SET proposed_minutes = NULL, confidence = NULL, "
                    "basis = 'No longer supported by collected evidence', evidence_ids_json = '[]', evidence_summary = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (now, row["id"]),
                )

    # -- views --------------------------------------------------------------
    def day_record(self, work_date: date) -> DayRecord:
        with self.db.connect() as conn:
            row = self._ensure_day(conn, work_date)
        return self._to_record(row, self._lines(row["id"]))

    def _lines(self, day_id: int) -> list[dict[str, Any]]:
        return self.db.query(
            "SELECT pa.*, p.xero_name AS project FROM project_allocations pa JOIN projects p ON p.id = pa.project_id "
            "WHERE pa.daily_allocation_id = ? ORDER BY p.xero_name",
            (day_id,),
        )

    def _to_record(self, row: dict[str, Any], lines: list[dict[str, Any]]) -> DayRecord:
        exc = self.exception_for(date.fromisoformat(row["work_date"]))
        return DayRecord(
            work_date=date.fromisoformat(row["work_date"]),
            day_type=row["day_type"],
            expected_minutes=row["expected_minutes"],
            lines=[AllocationLine(l["project"], l["confirmed_minutes"], l["proposed_minutes"]) for l in lines],
            status=row["status"],
            exception_type=exc["exception_type"] if exc else None,
            exception_description=exc["description"] if exc else None,
        )

    def month_view(self, year: int, month: int) -> list[dict[str, Any]]:
        """Day rows with project lines and validation issues for the dashboard."""
        self.ensure_month(year, month)
        days = month_dates(year, month)
        day_rows = self.db.query(
            "SELECT * FROM daily_allocations WHERE work_date BETWEEN ? AND ? ORDER BY work_date",
            (days[0].isoformat(), days[-1].isoformat()),
        )
        valid = self.active_project_names()
        xero = discovered_xero_names(self.db)
        out = []
        for row in day_rows:
            lines = self._lines(row["id"])
            record = self._to_record(row, lines)
            issues = validate_day(record, valid_projects=valid, xero_projects=xero, hours=self.hours,
                                  workday_minutes=self.workday_minutes)
            out.append({"day": row, "lines": lines, "record": record, "issues": issues,
                        "notes": json.loads(row["proposal_notes_json"] or "[]")})
        return out

    def validate(self, work_date: date) -> list[ValidationIssue]:
        return validate_day(
            self.day_record(work_date),
            valid_projects=self.active_project_names(),
            xero_projects=discovered_xero_names(self.db),
            hours=self.hours,
            workday_minutes=self.workday_minutes,
        )

    # -- edits ----------------------------------------------------------------
    def _revoke(self, conn: Any, day_row: dict[str, Any], reason: str) -> None:
        lines = conn.execute(
            "SELECT p.xero_name, pa.confirmed_minutes FROM project_allocations pa JOIN projects p ON p.id = pa.project_id "
            "WHERE pa.daily_allocation_id = ?", (day_row["id"],)
        ).fetchall()
        conn.execute(
            "UPDATE daily_allocations SET status = 'edited', approval_hash = NULL, approved_at = NULL, updated_at = ? WHERE id = ?",
            (utcnow_iso(), day_row["id"]),
        )
        conn.execute(
            "INSERT INTO approval_records(daily_allocation_id, work_date, action, approval_hash, snapshot_json, reason, created_at) "
            "VALUES (?, ?, 'revoked', ?, ?, ?, ?)",
            (day_row["id"], day_row["work_date"], day_row["approval_hash"],
             dumps([[l[0], l[1]] for l in lines]), reason, utcnow_iso()),
        )
        self.db.audit(conn, "daily_allocations", day_row["work_date"], "approval_revoked", {"reason": reason})

    def _mark_edited(self, conn: Any, day_row: dict[str, Any], reason: str) -> None:
        if day_row["status"] == "approved":
            self._revoke(conn, day_row, reason)
        else:
            conn.execute("UPDATE daily_allocations SET status = 'edited', updated_at = ? WHERE id = ?",
                         (utcnow_iso(), day_row["id"]))

    def _project_id(self, conn: Any, project: str) -> int:
        row = conn.execute("SELECT id, active FROM projects WHERE xero_name = ?", (project,)).fetchone()
        if row is None or not row["active"]:
            raise ValueError(f"'{project}' is not an active project in the mapping")
        return int(row["id"])

    def set_confirmed(self, work_date: date, project: str, minutes: int | None, note: str | None = None) -> None:
        """Set user-confirmed minutes for a project (adds a manual row if needed)."""
        if minutes is not None:
            require_int_minutes(minutes)
        with self.db.connect() as conn:
            day_row = self._ensure_day(conn, work_date)
            pid = self._project_id(conn, project)
            existing = conn.execute(
                "SELECT * FROM project_allocations WHERE daily_allocation_id = ? AND project_id = ?", (day_row["id"], pid)
            ).fetchone()
            now = utcnow_iso()
            if existing is None:
                conn.execute(
                    "INSERT INTO project_allocations(daily_allocation_id, project_id, confirmed_minutes, origin, basis, note, "
                    "created_at, updated_at) VALUES (?, ?, ?, 'manual', 'Added manually', ?, ?, ?)",
                    (day_row["id"], pid, minutes, note, now, now),
                )
                old = None
            else:
                old = existing["confirmed_minutes"]
                if old == minutes and (note is None or note == existing["note"]):
                    return
                conn.execute(
                    "UPDATE project_allocations SET confirmed_minutes = ?, note = COALESCE(?, note), updated_at = ? WHERE id = ?",
                    (minutes, note, now, existing["id"]),
                )
            self._mark_edited(conn, day_row, f"Edited {project}")
            self.db.audit(conn, "project_allocations", f"{work_date}:{project}", "confirmed_minutes_set",
                          {"old": old, "new": minutes, "note": note})

    def add_manual_project(self, work_date: date, project: str, minutes: int, note: str | None = None) -> None:
        require_int_minutes(minutes)
        with self.db.connect() as conn:
            day_row = self._ensure_day(conn, work_date)
            pid = self._project_id(conn, project)
            if conn.execute("SELECT 1 FROM project_allocations WHERE daily_allocation_id = ? AND project_id = ?",
                            (day_row["id"], pid)).fetchone():
                raise ValueError(f"'{project}' is already allocated on {work_date}; edit the existing row instead")
        self.set_confirmed(work_date, project, minutes, note or "Manual addition")

    def remove_project(self, work_date: date, project: str) -> None:
        with self.db.connect() as conn:
            day_row = self._ensure_day(conn, work_date)
            row = conn.execute(
                "SELECT pa.* FROM project_allocations pa JOIN projects p ON p.id = pa.project_id "
                "WHERE pa.daily_allocation_id = ? AND p.xero_name = ?", (day_row["id"], project)
            ).fetchone()
            if row is None:
                return
            conn.execute("DELETE FROM project_allocations WHERE id = ?", (row["id"],))
            self._mark_edited(conn, day_row, f"Removed {project}")
            self.db.audit(conn, "project_allocations", f"{work_date}:{project}", "removed",
                          {"confirmed_minutes": row["confirmed_minutes"], "proposed_minutes": row["proposed_minutes"]})

    def accept_proposals(self, work_date: date) -> int:
        """Copy proposed minutes into confirmed minutes where not yet confirmed."""
        with self.db.connect() as conn:
            day_row = self._ensure_day(conn, work_date)
            rows = conn.execute(
                "SELECT pa.id, p.xero_name, pa.proposed_minutes FROM project_allocations pa JOIN projects p ON p.id = pa.project_id "
                "WHERE pa.daily_allocation_id = ? AND pa.confirmed_minutes IS NULL AND pa.proposed_minutes IS NOT NULL",
                (day_row["id"],),
            ).fetchall()
            for row in rows:
                conn.execute("UPDATE project_allocations SET confirmed_minutes = proposed_minutes, updated_at = ? WHERE id = ?",
                             (utcnow_iso(), row["id"]))
            if rows:
                self._mark_edited(conn, day_row, "Accepted proposals")
                self.db.audit(conn, "daily_allocations", work_date.isoformat(), "proposals_accepted",
                              {"projects": {r["xero_name"]: r["proposed_minutes"] for r in rows}})
            return len(rows)

    def approve_day(self, work_date: date) -> list[ValidationIssue]:
        issues = self.validate(work_date)
        if has_errors(issues):
            raise ApprovalError(issues)
        record = self.day_record(work_date)
        lines = [(l.project, l.minutes) for l in record.lines]
        digest = approval_hash(work_date, record.day_type, record.expected_minutes, lines)
        now = utcnow_iso()
        with self.db.connect() as conn:
            day_row = self._get_day_row(conn, work_date)
            assert day_row is not None
            conn.execute(
                "UPDATE daily_allocations SET status = 'approved', approval_hash = ?, approved_at = ?, updated_at = ? WHERE id = ?",
                (digest, now, now, day_row["id"]),
            )
            conn.execute(
                "INSERT INTO approval_records(daily_allocation_id, work_date, action, approval_hash, snapshot_json, validation_json, created_at) "
                "VALUES (?, ?, 'approved', ?, ?, ?, ?)",
                (day_row["id"], work_date.isoformat(), digest, dumps(lines), dumps([i.as_dict() for i in issues]), now),
            )
            self.db.audit(conn, "daily_allocations", work_date.isoformat(), "approved", {"lines": lines, "hash": digest})
        return issues

    def revoke_approval(self, work_date: date, reason: str = "Revoked by user") -> None:
        with self.db.connect() as conn:
            day_row = self._get_day_row(conn, work_date)
            if day_row and day_row["status"] == "approved":
                self._revoke(conn, day_row, reason)

    def set_exception(self, exception: WorkdayExceptionIn) -> None:
        now = utcnow_iso()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO workday_exceptions(work_date, exception_type, expected_minutes, description, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(work_date) DO UPDATE SET exception_type = excluded.exception_type, "
                "expected_minutes = excluded.expected_minutes, description = excluded.description, updated_at = excluded.updated_at",
                (exception.work_date.isoformat(), exception.exception_type, exception.expected_minutes,
                 exception.description, now, now),
            )
            self.db.audit(conn, "workday_exceptions", exception.work_date.isoformat(), "set", exception.model_dump(mode="json"))
            day_row = self._get_day_row(conn, exception.work_date)
            if day_row and day_row["status"] == "approved":
                self._revoke(conn, day_row, "Exception changed")
            self._ensure_day(conn, exception.work_date)

    def clear_exception(self, work_date: date) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM workday_exceptions WHERE work_date = ?", (work_date.isoformat(),))
            self.db.audit(conn, "workday_exceptions", work_date.isoformat(), "cleared", {})
            day_row = self._get_day_row(conn, work_date)
            if day_row and day_row["status"] == "approved":
                self._revoke(conn, day_row, "Exception removed")
            self._ensure_day(conn, work_date)

    # -- Xero eligibility -----------------------------------------------------
    def approved_entries(self, dates: list[date]) -> tuple[dict[date, dict[str, int]], dict[date, str]]:
        """Approved, unchanged allocations for the given dates.

        Returns (entries, problems): ``problems`` maps dates that are *not*
        eligible to a reason, so callers can block entry for them.
        """
        entries: dict[date, dict[str, int]] = {}
        problems: dict[date, str] = {}
        for day in dates:
            row = self.db.query_one("SELECT * FROM daily_allocations WHERE work_date = ?", (day.isoformat(),))
            if row is None:
                problems[day] = "no allocation recorded"
                continue
            record = self._to_record(row, self._lines(row["id"]))
            if row["status"] != "approved":
                if record.requires_entry:
                    problems[day] = "not approved"
                continue
            digest = approval_hash(day, record.day_type, record.expected_minutes, [(l.project, l.minutes) for l in record.lines])
            if digest != row["approval_hash"]:
                problems[day] = "allocation changed after approval"
                continue
            entries[day] = {l.project: l.minutes for l in record.lines if isinstance(l.minutes, int) and l.minutes > 0}
        return entries, problems
