from __future__ import annotations

from datetime import UTC, date, datetime

from models.schemas import EvidenceIn
from services.evidence import find_overlaps, interval_minutes, list_evidence, merge_intervals, unmapped_summary

A = "Project - ACHIEVE (Palladium)"
B = "Project - PAS MIS - Design & Implementation"


def commit(sha="abc123", repo="acme/pas-mis", when=datetime(2026, 3, 2, 1, 0, tzinfo=UTC)):
    return EvidenceIn(
        source_type="github_commit", source_id=f"{repo}@{sha}", dedupe_key=f"github_commit:{sha}",
        organization="acme", repository=repo, occurred_at=when, activity_date=date(2026, 3, 2), title="Commit: fix",
    )


def event(cal="primary", ical="uid-1", title="PAS MIS workshop"):
    start = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)
    return EvidenceIn(
        source_type="calendar_event", source_id=f"{cal}:evt", dedupe_key=f"calendar_event:{ical}:{start.isoformat()}",
        calendar_id=cal, calendar_name=cal, occurred_at=start, ended_at=datetime(2026, 3, 2, 1, 0, tzinfo=UTC),
        activity_date=date(2026, 3, 2), title=title, response_status="accepted",
    )


def test_repeated_collection_does_not_duplicate(ctx):
    first = ctx.evidence.ingest([commit(), event()])
    second = ctx.evidence.ingest([commit(), event()])
    assert (first.new, second.new, second.unchanged) == (2, 0, 2)
    assert len(ctx.db.query("SELECT * FROM evidence_records")) == 2


def test_changed_record_is_updated_not_duplicated(ctx):
    ctx.evidence.ingest([event(title="PAS MIS workshop")])
    result = ctx.evidence.ingest([event(title="PAS MIS workshop (moved)")])
    assert result.updated == 1
    assert ctx.db.query_one("SELECT title FROM evidence_records")["title"] == "PAS MIS workshop (moved)"


def test_same_event_in_two_calendars_is_marked_duplicate(ctx):
    ctx.evidence.ingest([event(cal="primary"), event(cal="team@example.com")])
    rows = ctx.db.query("SELECT id, duplicate_of FROM evidence_records ORDER BY id")
    assert rows[0]["duplicate_of"] is None
    assert rows[1]["duplicate_of"] == rows[0]["id"]


def test_same_commit_in_two_repos_is_duplicate(ctx):
    ctx.evidence.ingest([commit(repo="acme/pas-mis"), commit(repo="acme/pas-mis-mirror")])
    dupes = ctx.db.query("SELECT * FROM evidence_records WHERE duplicate_of IS NOT NULL")
    assert len(dupes) == 1


def test_classification_and_unmapped(ctx):
    ctx.evidence.ingest([commit(), commit(sha="zzz", repo="acme/website")])
    rows = {r["repository"]: r for r in list_evidence(ctx.db, date(2026, 3, 1), date(2026, 3, 31))}
    assert rows["acme/pas-mis"]["project_name"] == B
    assert rows["acme/website"]["project_name"] == "Unmapped"
    summary = unmapped_summary(ctx.db, date(2026, 3, 1), date(2026, 3, 31))
    assert [r["repository"] for r in summary["repositories"]] == ["acme/website"]


def test_manual_classification_survives_recollection(ctx):
    ctx.evidence.ingest([commit(sha="zzz", repo="acme/website")])
    record_id = ctx.db.query_one("SELECT id FROM evidence_records")["id"]
    ctx.evidence.set_review(record_id, "accepted", A)
    ctx.evidence.ingest([commit(sha="zzz", repo="acme/website")])
    row = ctx.db.query_one("SELECT * FROM evidence_records")
    assert row["classification"] == "manual"
    assert row["review_status"] == "accepted"


def test_audit_trail_records_collection(ctx):
    ctx.evidence.ingest([commit()])
    actions = {r["action"] for r in ctx.db.audit_log("evidence_records")}
    assert "collected" in actions


def test_merge_and_overlap():
    t = lambda h, m=0: datetime(2026, 3, 2, h, m, tzinfo=UTC)  # noqa: E731
    merged = merge_intervals([(t(1), t(2)), (t(1, 30), t(3)), (t(5), t(6))])
    assert merged == [(t(1), t(3)), (t(5), t(6))]
    assert interval_minutes([(t(1), t(2)), (t(1, 30), t(3))]) == 120
    overlaps = find_overlaps([("a", t(1), t(2)), ("b", t(1, 30), t(3)), ("c", t(4), t(5))])
    assert [(o.first_id, o.second_id, o.minutes) for o in overlaps] == [("a", "b", 30)]
