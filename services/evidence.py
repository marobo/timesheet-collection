"""Evidence ingestion, classification, de-duplication, and overlap detection."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from core.mapping import UNMAPPED, ClassificationResult, Classifier
from core.timeutils import parse_iso_datetime, utcnow_iso
from models.database import Database, dumps
from models.schemas import EvidenceIn

CONTENT_FIELDS = (
    "dedupe_key",
    "organization",
    "repository",
    "calendar_id",
    "calendar_name",
    "activity_date",
    "occurred_at",
    "ended_at",
    "all_day",
    "duration_minutes",
    "title",
    "description",
    "url",
    "response_status",
    "event_status",
    "transparency",
    "excluded_reason",
    "metadata_json",
)
CLASSIFICATION_FIELDS = ("project_id", "classification", "classification_reason", "confidence")


@dataclass
class IngestResult:
    seen: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0


Interval = tuple[datetime, datetime]


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Merge overlapping or touching intervals."""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    merged: list[Interval] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def interval_minutes(intervals: Iterable[Interval]) -> int:
    return int(sum((e - s).total_seconds() for s, e in merge_intervals(intervals)) // 60)


@dataclass(frozen=True)
class Overlap:
    first_id: Any
    second_id: Any
    minutes: int


def find_overlaps(events: Sequence[tuple[Any, datetime, datetime]]) -> list[Overlap]:
    """Pairs of events whose time ranges overlap, with the overlap length."""
    ordered = sorted(events, key=lambda e: (e[1], e[2]))
    overlaps: list[Overlap] = []
    for i, (id_a, start_a, end_a) in enumerate(ordered):
        for id_b, start_b, end_b in ordered[i + 1 :]:
            if start_b >= end_a:
                break
            overlap = min(end_a, end_b) - max(start_a, start_b)
            if overlap.total_seconds() > 0:
                overlaps.append(Overlap(id_a, id_b, int(overlap.total_seconds() // 60)))
    return overlaps


def _utc(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt else None


class EvidenceService:
    def __init__(self, db: Database, classifier: Classifier, project_ids: dict[str, int]) -> None:
        self.db = db
        self.classifier = classifier
        self.project_ids = project_ids

    def classify(self, record: EvidenceIn | dict[str, Any]) -> ClassificationResult:
        get = record.get if isinstance(record, dict) else lambda k: getattr(record, k)
        if get("source_type") == "calendar_event":
            return self.classifier.classify_text(get("title") or "", get("description"))
        repository = get("repository")
        if not repository:
            return ClassificationResult(None, "unmapped", "low", "No repository recorded")
        return self.classifier.classify_repository(repository)

    def _row(self, record: EvidenceIn) -> dict[str, Any]:
        return {
            "dedupe_key": record.dedupe_key,
            "organization": record.organization,
            "repository": record.repository,
            "calendar_id": record.calendar_id,
            "calendar_name": record.calendar_name,
            "activity_date": record.activity_date.isoformat(),
            "occurred_at": _utc(record.occurred_at),
            "ended_at": _utc(record.ended_at),
            "all_day": int(record.all_day),
            "duration_minutes": record.duration_minutes,
            "title": record.title,
            "description": record.description,
            "url": record.url,
            "response_status": record.response_status,
            "event_status": record.event_status,
            "transparency": record.transparency,
            "excluded_reason": record.excluded_reason,
            "metadata_json": dumps(record.metadata),
        }

    def ingest(self, records: Iterable[EvidenceIn], run_id: int | None = None) -> IngestResult:
        """Upsert records keyed by (source_type, source_id). Idempotent."""
        result = IngestResult()
        now = utcnow_iso()
        with self.db.connect() as conn:
            for record in records:
                result.seen += 1
                row = self._row(record)
                cls = self.classify(record)
                cls_row = {
                    "project_id": self.project_ids.get(cls.project) if cls.project else None,
                    "classification": cls.classification,
                    "classification_reason": cls.reason,
                    "confidence": cls.confidence,
                }
                existing = conn.execute(
                    "SELECT * FROM evidence_records WHERE source_type = ? AND source_id = ?",
                    (record.source_type, record.source_id),
                ).fetchone()
                if existing is None:
                    cols = {
                        "source_type": record.source_type,
                        "source_id": record.source_id,
                        **row,
                        **cls_row,
                        "review_status": "pending",
                        "first_collection_run_id": run_id,
                        "last_collection_run_id": run_id,
                        "collected_at": now,
                        "updated_at": now,
                    }
                    cur = conn.execute(
                        f"INSERT INTO evidence_records({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        list(cols.values()),
                    )
                    self.db.audit(conn, "evidence_records", cur.lastrowid, "collected", {"source_id": record.source_id})
                    result.new += 1
                    continue
                updates = {k: v for k, v in row.items() if existing[k] != v}
                if existing["classification"] != "manual":
                    updates.update({k: v for k, v in cls_row.items() if existing[k] != v})
                if updates:
                    sets = ", ".join(f"{k} = ?" for k in updates)
                    conn.execute(
                        f"UPDATE evidence_records SET {sets}, last_collection_run_id = ?, updated_at = ? WHERE id = ?",
                        [*updates.values(), run_id, now, existing["id"]],
                    )
                    self.db.audit(conn, "evidence_records", existing["id"], "updated_by_collection", {"fields": sorted(updates)})
                    result.updated += 1
                else:
                    conn.execute(
                        "UPDATE evidence_records SET last_collection_run_id = ? WHERE id = ?", (run_id, existing["id"])
                    )
                    result.unchanged += 1
        self.mark_duplicates()
        return result

    def mark_duplicates(self) -> int:
        """Point records that share a dedupe key at the earliest record."""
        with self.db.connect() as conn:
            conn.execute("UPDATE evidence_records SET duplicate_of = NULL")
            cur = conn.execute(
                "UPDATE evidence_records SET duplicate_of = ("
                "  SELECT MIN(e2.id) FROM evidence_records e2 WHERE e2.dedupe_key = evidence_records.dedupe_key"
                ") WHERE id > (SELECT MIN(e3.id) FROM evidence_records e3 WHERE e3.dedupe_key = evidence_records.dedupe_key)"
            )
            return cur.rowcount

    def reclassify_all(self) -> int:
        """Re-run classification after mapping changes (manual choices are kept)."""
        changed = 0
        rows = self.db.query("SELECT * FROM evidence_records WHERE classification != 'manual'")
        with self.db.connect() as conn:
            for row in rows:
                cls = self.classify(row)
                pid = self.project_ids.get(cls.project) if cls.project else None
                if (pid, cls.classification, cls.confidence, cls.reason) != (
                    row["project_id"], row["classification"], row["confidence"], row["classification_reason"]
                ):
                    conn.execute(
                        "UPDATE evidence_records SET project_id = ?, classification = ?, confidence = ?, "
                        "classification_reason = ?, updated_at = ? WHERE id = ?",
                        (pid, cls.classification, cls.confidence, cls.reason, utcnow_iso(), row["id"]),
                    )
                    changed += 1
            if changed:
                self.db.audit(conn, "evidence_records", None, "reclassified", {"changed": changed})
        return changed

    def set_review(self, evidence_id: int, status: str, project_name: str | None = None) -> None:
        """Accept/reject evidence and optionally assign a project manually."""
        if status not in {"pending", "accepted", "rejected"}:
            raise ValueError(f"Invalid review status {status!r}")
        with self.db.connect() as conn:
            if project_name is not None:
                if project_name == UNMAPPED:
                    pid = None
                elif project_name in self.project_ids:
                    pid = self.project_ids[project_name]
                else:
                    raise ValueError(f"Unknown project {project_name!r}")
                conn.execute(
                    "UPDATE evidence_records SET project_id = ?, classification = 'manual', confidence = 'high', "
                    "classification_reason = 'Assigned manually', review_status = ?, updated_at = ? WHERE id = ?",
                    (pid, status, utcnow_iso(), evidence_id),
                )
            else:
                conn.execute(
                    "UPDATE evidence_records SET review_status = ?, updated_at = ? WHERE id = ?",
                    (status, utcnow_iso(), evidence_id),
                )
            self.db.audit(conn, "evidence_records", evidence_id, "reviewed", {"status": status, "project": project_name})


def list_evidence(
    db: Database,
    start: date,
    end: date,
    *,
    source_types: Sequence[str] | None = None,
    project: str | None = None,
    confidence: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    sql = (
        "SELECT e.*, COALESCE(p.xero_name, ?) AS project_name FROM evidence_records e "
        "LEFT JOIN projects p ON p.id = e.project_id WHERE e.activity_date BETWEEN ? AND ?"
    )
    params: list[Any] = [UNMAPPED, start.isoformat(), end.isoformat()]
    if source_types:
        sql += f" AND e.source_type IN ({', '.join('?' * len(source_types))})"
        params += list(source_types)
    if project:
        if project == UNMAPPED:
            sql += " AND e.project_id IS NULL"
        else:
            sql += " AND p.xero_name = ?"
            params.append(project)
    if confidence:
        sql += f" AND e.confidence IN ({', '.join('?' * len(confidence))})"
        params += list(confidence)
    rows = db.query(sql + " ORDER BY e.occurred_at", params)
    for row in rows:
        row["metadata"] = json.loads(row.pop("metadata_json") or "{}")
    return rows


def usable_for_inference(row: dict[str, Any]) -> bool:
    """Evidence that may inform a proposal (not excluded, duplicate, or rejected)."""
    return not row.get("excluded_reason") and row.get("duplicate_of") is None and row.get("review_status") != "rejected"


def unmapped_summary(db: Database, start: date, end: date) -> dict[str, list[dict[str, Any]]]:
    repos = db.query(
        "SELECT repository, COUNT(*) AS records, MIN(activity_date) AS first_date, MAX(activity_date) AS last_date, "
        "GROUP_CONCAT(DISTINCT classification) AS classifications "
        "FROM evidence_records WHERE source_type != 'calendar_event' AND project_id IS NULL "
        "AND activity_date BETWEEN ? AND ? GROUP BY repository ORDER BY records DESC",
        (start.isoformat(), end.isoformat()),
    )
    events = db.query(
        "SELECT id, activity_date, title, calendar_name, classification, classification_reason, url "
        "FROM evidence_records WHERE source_type = 'calendar_event' AND project_id IS NULL AND excluded_reason IS NULL "
        "AND duplicate_of IS NULL AND activity_date BETWEEN ? AND ? ORDER BY occurred_at",
        (start.isoformat(), end.isoformat()),
    )
    return {"repositories": repos, "calendar_events": events}


def evidence_interval(row: dict[str, Any]) -> Interval | None:
    if row.get("all_day") or not row.get("ended_at"):
        return None
    return parse_iso_datetime(row["occurred_at"]), parse_iso_datetime(row["ended_at"])
