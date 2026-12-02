"""Playwright tests against a local mock page. No real Xero page is touched."""

from __future__ import annotations

from datetime import date

import pytest

from core.hours import HoursFormat
from core.settings import PROJECT_ROOT
from core.timeutils import month_dates
from services.xero_browser import (
    SAVE_DRAFT_CONFIRMATION,
    BrowserWorker,
    PageChangedError,
    PlanBlockedError,
    ProfileNotVerifiedError,
    SelectorProfile,
    SubmissionBlockedError,
    XeroAutomationController,
    XeroTimesheetPage,
    apply_plan,
    assert_safe_to_click,
    parse_display_date,
    plan_week,
    verify_plan,
)

A = "Project - ACHIEVE (Palladium)"
B = "Project - PAS MIS - Design & Implementation"
MARCH = set(month_dates(2026, 3))
HOURS = HoursFormat("decimal", 2, "balance_daily")


@pytest.fixture
def profile() -> SelectorProfile:
    shipped = SelectorProfile.load(PROJECT_ROOT / "config" / "xero_selectors.json")
    # The mock page is a known structure, so the test marks the profile verified.
    return shipped.model_copy(update={"verified_against_live_page": True, "settle_timeout_ms": 50})


@pytest.fixture
def xpage(page, mock_page_url, profile) -> XeroTimesheetPage:
    page.goto(mock_page_url)
    return XeroTimesheetPage(page, profile)


def submitted(page) -> bool:
    return page.evaluate("window.__submitClicked")


def full_week(minutes_a: int, minutes_b: int) -> dict[date, dict[str, int]]:
    return {date(2026, 3, d): {A: minutes_a, B: minutes_b} for d in range(2, 7)}


def test_parse_display_date_variants():
    ref = date(2026, 3, 8)
    assert parse_display_date("Mon 2 Mar", ref) == date(2026, 3, 2)
    assert parse_display_date("Week ending 8 Mar 2026") == date(2026, 3, 8)
    assert parse_display_date("Mar 2, 2026") == date(2026, 3, 2)
    assert parse_display_date("02/03", ref) == date(2026, 3, 2)
    assert parse_display_date("Wed 31 Dec", date(2027, 1, 3)) == date(2026, 12, 31)
    assert parse_display_date("Earnings Rate", ref) is None
    assert parse_display_date("1 Mar 2026Week ending 8 Mar 2026") == date(2026, 3, 1)
    assert parse_display_date("Mon 2 Mar") is None  # no year and no reference: do not guess


def test_inspect_discovers_structure(xpage):
    snap = xpage.inspect()
    assert snap.ok, snap.issues
    assert snap.week_ending == date(2026, 3, 8) and snap.week_ending_confirmed
    assert snap.dates == [date(2026, 3, d) for d in range(2, 9)]
    assert snap.period == (date(2026, 3, 1), date(2026, 3, 31))
    assert snap.earnings_rate_scope == "row"
    assert "Timesheets" in snap.earnings_rate_options
    assert A in snap.tracking_options and B in snap.tracking_options
    assert snap.has_save_draft and snap.has_submit and snap.has_add_row
    assert snap.available_weeks[0] == date(2026, 3, 1) and snap.available_weeks[-1] == date(2026, 4, 5)
    achieve = next(r for r in snap.rows if r.tracking == A)
    assert achieve.earnings_rate == "Timesheets"
    assert achieve.cells[date(2026, 3, 2)].value == "3.00" and achieve.row_total == "3.00"
    assert snap.daily_totals[date(2026, 3, 7)] == "1.50"


def test_discovery_report_excludes_secrets(xpage):
    report = xpage.discovery_report()
    assert report["tables"] and report["controls"]
    assert "cookie" not in str(report).lower()
    assert report["profile_check"]["week_ending"] == "2026-03-08"


def test_select_week_partial_first_week(xpage):
    snap = xpage.select_week(date(2026, 3, 1))
    assert snap.week_ending == date(2026, 3, 1)
    assert snap.dates[0] == date(2026, 2, 23)
    plan = plan_week(snap, {date(2026, 3, 1): {}}, {}, MARCH, HOURS, xpage.profile)
    assert plan.in_scope_dates == [date(2026, 3, 1)]
    assert any("outside the selected month" in w for w in plan.warnings)


def test_plan_flags_existing_value_and_new_row(xpage):
    snap = xpage.inspect()
    entries = full_week(235, 235)
    plan = plan_week(snap, entries, {}, MARCH, HOURS, xpage.profile)
    assert not plan.blockers, plan.blockers
    overwrite = [c for c in plan.changes if c.action == "overwrite"]
    assert [(c.work_date, c.current_text) for c in overwrite] == [(date(2026, 3, 2), "3.00")]
    assert all(c.action == "new_row" for c in plan.changes if c.project == B)
    assert {c.new_text for c in plan.changes if c.work_date == date(2026, 3, 3)} == {"3.91", "3.92"}
    assert any("Overtime" in w for w in plan.warnings)  # unrelated row preserved, flagged


def test_fill_refused_when_profile_not_verified(xpage):
    xpage.profile = xpage.profile.model_copy(update={"verified_against_live_page": False})
    plan = plan_week(xpage.inspect(), full_week(470, 0), {}, MARCH, HOURS, xpage.profile)
    with pytest.raises(ProfileNotVerifiedError):
        apply_plan(xpage, plan, set())


def test_overwrite_requires_confirmation(xpage):
    plan = plan_week(xpage.inspect(), {date(2026, 3, 2): {A: 470}}, {}, MARCH, HOURS, xpage.profile)
    with pytest.raises(PlanBlockedError, match="confirmation"):
        apply_plan(xpage, plan, set())
    assert xpage.page.locator("input[data-date='2026-03-02']").first.input_value() == "3.00"


def test_fill_verify_and_save_draft_without_submit(xpage):
    entries = full_week(235, 235)
    plan = plan_week(xpage.inspect(), entries, {}, MARCH, HOURS, xpage.profile)
    confirmed = {c.change_id for c in plan.confirmations_required}
    result = apply_plan(xpage, plan, confirmed)
    assert B in result.created_rows
    verification = verify_plan(xpage, plan, HOURS)
    assert verification.passed, verification.mismatches
    assert verification.checked_cells == 10
    snap = xpage.inspect()
    assert snap.daily_totals[date(2026, 3, 2)] == "7.83"
    assert snap.daily_totals[date(2026, 3, 7)] == "1.50"  # unrelated Overtime value untouched
    with pytest.raises(SubmissionBlockedError):
        xpage.save_draft("yes")
    outcome = xpage.save_draft(SAVE_DRAFT_CONFIRMATION)
    assert outcome["confirmation_text"] == "Draft saved"
    assert xpage.page.evaluate("window.__draftSaved") is True
    assert not submitted(xpage.page)


def test_verification_detects_manual_tampering(xpage):
    plan = plan_week(xpage.inspect(), {date(2026, 3, 3): {A: 470}}, {}, MARCH, HOURS, xpage.profile)
    apply_plan(xpage, plan, set())
    xpage.page.locator("input[data-date='2026-03-03']").first.fill("7.50")
    xpage.page.locator("input[data-date='2026-03-03']").first.press("Tab")
    result = verify_plan(xpage, plan, HOURS)
    assert not result.passed
    assert any("expected 7.83" in m for m in result.mismatches)


def test_page_change_after_preview_stops_fill(xpage):
    plan = plan_week(xpage.inspect(), {date(2026, 3, 3): {A: 470}}, {}, MARCH, HOURS, xpage.profile)
    xpage.page.locator("input[data-date='2026-03-03']").first.fill("1.00")
    with pytest.raises(PageChangedError):
        apply_plan(xpage, plan, set())


def test_conflicting_unapproved_value_blocks(xpage):
    # ACHIEVE already has 3.00 on Monday; approving only PAS MIS that day must block.
    plan = plan_week(xpage.inspect(), {date(2026, 3, 2): {B: 470}}, {}, MARCH, HOURS, xpage.profile)
    assert any("not in the approved allocation" in b for b in plan.blockers)


def test_unapproved_days_block(xpage):
    plan = plan_week(xpage.inspect(), {}, {date(2026, 3, 4): "not approved"}, MARCH, HOURS, xpage.profile)
    assert any("not approved" in b for b in plan.blockers)


def test_duplicate_rows_are_ambiguous(xpage):
    xpage.page.click("#add-row")
    xpage.page.locator("#body tr").last.locator("select").nth(1).select_option(label=A)
    plan = plan_week(xpage.inspect(), {date(2026, 3, 3): {A: 470}}, {}, MARCH, HOURS, xpage.profile)
    assert any("ambiguous" in b for b in plan.blockers)


def test_unknown_project_blocks(xpage):
    plan = plan_week(xpage.inspect(), {date(2026, 3, 3): {"Project - Not In Xero": 470}}, {}, MARCH, HOURS, xpage.profile)
    assert any("not an available tracking category" in b for b in plan.blockers)


def test_safe_click_guard(profile):
    for label in ("Submit", "Submit timesheet", "Approve", "Finalise", "  submit  "):
        with pytest.raises(SubmissionBlockedError):
            assert_safe_to_click(label, profile)
    permissive = profile.model_copy(update={"forbidden_action_pattern": "$^"})
    with pytest.raises(SubmissionBlockedError):
        assert_safe_to_click("Submit", permissive)  # hard-coded guard cannot be configured away
    assert_safe_to_click("Save draft", profile)


def test_missing_grid_is_reported(page, profile):
    page.set_content("<html><body><h1>Login</h1><button>Submit</button></body></html>")
    snap = XeroTimesheetPage(page, profile).inspect()
    assert not snap.ok
    assert "No timesheet grid" in snap.issues[0]


def test_controller_end_to_end_in_worker_thread(mock_page_url, profile):
    worker = BrowserWorker(headless=True)
    controller = XeroAutomationController(worker, profile, HOURS, timesheet_url=mock_page_url, allowed_url_prefix="file://")
    try:
        controller.launch()
        snap = controller.inspect()
        assert snap.week_ending == date(2026, 3, 8)
        with pytest.raises(SubmissionBlockedError):
            controller.save_draft(SAVE_DRAFT_CONFIRMATION)  # no verification yet
        plan = controller.preview({date(2026, 3, 4): {A: 470}}, {}, MARCH)
        controller.fill({c.change_id for c in plan.confirmations_required})
        assert controller.verify().passed
        assert controller.save_draft(SAVE_DRAFT_CONFIRMATION)["clicked"] == "Save draft"
        assert worker.call(lambda p: p.evaluate("window.__submitClicked")) is False
    finally:
        worker.stop()


def test_controller_refuses_non_xero_url(mock_page_url, profile):
    worker = BrowserWorker(headless=True)
    controller = XeroAutomationController(worker, profile, HOURS, timesheet_url=mock_page_url)
    try:
        controller.launch()
        with pytest.raises(Exception, match="not the Xero timesheet"):
            controller.inspect()
    finally:
        worker.stop()
