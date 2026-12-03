from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from core.timeutils import get_zone
from models.schemas import EvidenceIn, WorkdayExceptionIn
from services.allocation import AllocationPolicy, ApprovalError, propose_day

DILI = get_zone("Asia/Dili")
A = "Project - ACHIEVE (Palladium)"
B = "Project - PAS MIS - Design & Implementation"
MON = date(2026, 3, 2)
_ids = iter(range(1, 10_000))


def local(h, m=0, d=MON):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=DILI)


def cal(project, start, end, *, response="accepted", excluded=None, confidence="medium"):
    return {
        "id": next(_ids), "source_type": "calendar_event", "project_name": project,
        "occurred_at": start.astimezone(UTC).isoformat(), "ended_at": end.astimezone(UTC).isoformat(),
        "all_day": 0, "excluded_reason": excluded, "duplicate_of": None, "review_status": "pending",
        "response_status": response, "confidence": confidence, "repository": None, "activity_date": MON.isoformat(),
    }


def gh(project, repo="acme/pas-mis"):
    return {
        "id": next(_ids), "source_type": "github_commit", "project_name": project, "occurred_at": local(10).isoformat(),
        "ended_at": None, "all_day": 0, "excluded_reason": None, "duplicate_of": None, "review_status": "pending",
        "response_status": None, "confidence": "high", "repository": repo, "activity_date": MON.isoformat(),
    }


def propose(evidence, *, day_type="workday", expected=470, policy=AllocationPolicy()):
    return propose_day(MON, evidence, tz=DILI, day_type=day_type, expected_minutes=expected, policy=policy)


def by_project(proposal):
    return {p.project: p for p in proposal.projects}


def test_no_evidence_requires_manual_entry():
    proposal = propose([])
    assert proposal.projects == []
    assert any("No attributable evidence" in n for n in proposal.notes)


def test_github_only_never_invents_duration():
    # 10 commits on A and 1 on B must NOT be turned into a 10:1 split.
    proposal = propose([gh(A, "acme/achieve-x") for _ in range(10)] + [gh(B)])
    projects = by_project(proposal)
    assert projects[A].proposed_minutes is None
    assert projects[B].proposed_minutes is None
    assert any("cannot be split" in n for n in proposal.notes)


def test_single_project_remainder_is_proposed_with_medium_confidence():
    proposal = propose([cal(B, local(9), local(11)), gh(B)])
    p = by_project(proposal)[B]
    assert p.proposed_minutes == 470
    assert p.confidence == "medium"
    assert "only project with evidence" in p.basis


def test_remainder_policy_can_be_disabled():
    proposal = propose([cal(B, local(9), local(11))], policy=AllocationPolicy(remainder_to_single_project=False))
    assert by_project(proposal)[B].proposed_minutes == 120
    assert by_project(proposal)[B].confidence == "high"


def test_overlapping_events_same_project_count_once():
    proposal = propose([cal(A, local(9), local(11)), cal(A, local(10), local(12)), cal(B, local(14), local(15))])
    assert by_project(proposal)[A].proposed_minutes == 180
    assert by_project(proposal)[B].proposed_minutes == 60
    assert any("counted once" in n for n in proposal.notes)


def test_overlap_between_projects_is_contested_not_double_counted():
    proposal = propose([cal(A, local(9), local(11)), cal(B, local(10), local(12))])
    projects = by_project(proposal)
    assert projects[A].proposed_minutes == 60
    assert projects[B].proposed_minutes == 60
    assert proposal.contested_minutes == 60


def test_excluded_events_are_ignored():
    proposal = propose([
        cal(A, local(9), local(10), excluded="cancelled"),
        cal(A, local(10), local(11), excluded="marked_free"),
        cal(A, local(11), local(12), excluded="declined"),
    ])
    assert proposal.projects == []
    assert any("Ignored for inference" in n for n in proposal.notes)


def test_tentative_response_lowers_confidence():
    proposal = propose([cal(A, local(9), local(10), response="tentative"), cal(B, local(11), local(12))])
    assert by_project(proposal)[A].confidence == "medium"


def test_unmapped_evidence_blocks_remainder():
    proposal = propose([cal(B, local(9), local(10)), cal(None, local(13), local(14))])
    assert by_project(proposal)[B].proposed_minutes == 60
    assert any("unclassified" in n for n in proposal.notes)


def test_weekend_and_leave_get_no_proposals():
    weekend = propose([gh(B)], day_type="weekend", expected=0)
    assert weekend.projects == [] and any("non-working day" in n for n in weekend.notes)
    leave = propose([cal(A, local(9), local(10))], day_type="exception", expected=0)
    assert leave.projects == []


def test_event_spanning_midnight_is_clipped():
    proposal = propose([cal(A, local(22), local(2, d=MON + timedelta(days=1)))],
                       policy=AllocationPolicy(remainder_to_single_project=False))
    assert by_project(proposal)[A].proposed_minutes == 120


# -- persistence -----------------------------------------------------------
def _seed(ctx):
    start = datetime(2026, 3, 2, 9, 0, tzinfo=DILI)
    ctx.evidence.ingest([
        EvidenceIn(source_type="calendar_event", source_id="primary:e1", dedupe_key="calendar_event:e1",
                   calendar_id="primary", calendar_name="Primary", occurred_at=start, ended_at=start + timedelta(hours=2),
                   activity_date=MON, title="PAS MIS planning", response_status="accepted"),
        EvidenceIn(source_type="github_commit", source_id="acme/pas-mis@1", dedupe_key="github_commit:1",
                   organization="acme", repository="acme/pas-mis", occurred_at=start, activity_date=MON, title="Commit"),
    ])


def test_generate_proposals_keeps_confirmed_separate(ctx):
    _seed(ctx)
    service = ctx.allocation
    service.generate_month(2026, 3)
    record = service.day_record(MON)
    assert [(l.project, l.proposed_minutes, l.minutes) for l in record.lines] == [(B, 470, None)]
    with pytest.raises(ApprovalError):
        service.approve_day(MON)  # proposals are not confirmations
    assert service.accept_proposals(MON) == 1
    service.approve_day(MON)
    assert service.day_record(MON).status == "approved"


def test_regeneration_does_not_touch_confirmed_or_approved(ctx):
    _seed(ctx)
    service = ctx.allocation
    service.generate_month(2026, 3)
    service.set_confirmed(MON, B, 400)
    service.add_manual_project(MON, A, 70, "Report writing")
    service.generate_month(2026, 3)
    lines = {l.project: l.minutes for l in service.day_record(MON).lines}
    assert lines == {A: 70, B: 400}
    service.approve_day(MON)
    result = service.generate_month(2026, 3)
    assert MON in result.skipped_approved


def test_edit_after_approval_revokes_and_blocks_entry(ctx):
    _seed(ctx)
    service = ctx.allocation
    service.generate_month(2026, 3)
    service.accept_proposals(MON)
    service.approve_day(MON)
    entries, problems = service.approved_entries([MON])
    assert entries == {MON: {B: 470}} and not problems
    service.set_confirmed(MON, B, 460)
    entries, problems = service.approved_entries([MON])
    assert MON not in entries and problems[MON] == "not approved"
    actions = [r["action"] for r in ctx.db.query("SELECT action FROM approval_records ORDER BY id")]
    assert actions == ["approved", "revoked"]


def test_tampered_allocation_after_approval_is_rejected(ctx):
    _seed(ctx)
    service = ctx.allocation
    service.generate_month(2026, 3)
    service.accept_proposals(MON)
    service.approve_day(MON)
    ctx.db.execute("UPDATE project_allocations SET confirmed_minutes = 999")
    _, problems = service.approved_entries([MON])
    assert problems[MON] == "allocation changed after approval"


def test_exceptions_change_expected_minutes(ctx):
    service = ctx.allocation
    service.set_exception(WorkdayExceptionIn(work_date=MON, exception_type="public_holiday", description="Holiday"))
    record = service.day_record(MON)
    assert (record.day_type, record.expected_minutes) == ("exception", 0)
    service.approve_day(MON)
    with pytest.raises(ValueError):
        WorkdayExceptionIn(work_date=MON, exception_type="reduced_day", description="Half day")
    service.set_exception(WorkdayExceptionIn(work_date=MON, exception_type="reduced_day", expected_minutes=240,
                                             description="Half day agreed"))
    assert service.day_record(MON).status == "edited"  # approval revoked by exception change
    service.clear_exception(MON)
    assert service.day_record(MON).expected_minutes == 470


def test_negative_and_float_minutes_rejected(ctx):
    service = ctx.allocation
    with pytest.raises(ValueError):
        service.set_confirmed(MON, B, -1)
    with pytest.raises(TypeError):
        service.set_confirmed(MON, B, 7.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        service.set_confirmed(MON, "Not a project", 60)


def test_duplicate_manual_project_rejected(ctx):
    service = ctx.allocation
    service.add_manual_project(MON, A, 60)
    with pytest.raises(ValueError, match="already allocated"):
        service.add_manual_project(MON, A, 60)
