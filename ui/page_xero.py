"""E. Xero automation page (visible browser, manual login, never submits)."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import streamlit as st

from core.timeutils import month_dates, weekly_segments
from services.projects import record_xero_tracking_options
from services.xero_browser import SAVE_DRAFT_CONFIRMATION, GridSnapshot, XeroAutomationError, summarize_changes
from services.xero_runs import recent_xero_runs, record_xero_run
from ui.common import get_ctx, safe_message, selected_month, xero_controller

ACTION_LABELS = {"fill": "Fill empty cell", "overwrite": "Overwrite existing value", "unchanged": "Already correct",
                 "new_row": "Create row + fill"}


def _attempt(ctx, action: str, fn, *, week: date | None = None):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - Playwright and automation errors are shown to the user
        message = safe_message(ctx, exc)
        record_xero_run(ctx.db, action, "blocked" if isinstance(exc, XeroAutomationError) else "failed",
                        week_ending=week, message=message[:1000])
        st.error(f"{action.replace('_', ' ').title()} stopped safely: {message}")
        return None


def _snapshot_view(snap: GridSnapshot) -> None:
    c = st.columns(4)
    c[0].metric("Week ending", f"{snap.week_ending:%a %d %b %Y}" if snap.week_ending else "—")
    c[1].metric("Date columns", len(snap.dates))
    c[2].metric("Rows", len(snap.rows))
    c[3].metric("Grid OK", "yes" if snap.ok else "no")
    if snap.period:
        st.caption(f"Timesheet period: {snap.period[0]:%d %b %Y} – {snap.period[1]:%d %b %Y}")
    st.caption(
        f"Earnings rate scope: {snap.earnings_rate_scope} · Save draft found: {snap.has_save_draft} · "
        f"Submit detected (never clicked): {snap.has_submit} · Add row: {snap.has_add_row}"
    )
    for issue in snap.issues:
        st.error(issue)
    for warning in snap.warnings:
        st.warning(warning)
    if snap.rows:
        st.dataframe(pd.DataFrame([
            {"Row": r.index + 1, "Earnings rate": r.earnings_rate, "Tracking": r.tracking,
             **{f"{d:%a %d}": (r.cells[d].value if d in r.cells else "") for d in snap.dates}, "Row total": r.row_total}
            for r in snap.rows
        ]), hide_index=True)
    if snap.daily_totals:
        st.caption("Daily totals: " + ", ".join(f"{d:%a %d}: {v}" for d, v in sorted(snap.daily_totals.items())))
    if snap.tracking_options:
        st.caption("Tracking categories offered: " + "; ".join(snap.tracking_options))


def render() -> None:
    ctx = get_ctx()
    controller = xero_controller()
    year, month = selected_month()
    in_month = set(month_dates(year, month))
    st.title("Xero automation")
    st.warning(
        "This tool **never submits, approves, or finalises** a timesheet. It types approved values into a visible "
        "browser that you control and can save a draft only after you confirm. Review and submit in Xero yourself."
    )
    profile = controller.profile
    if not profile.verified_against_live_page:
        st.error(
            "The selector profile (`config/xero_selectors.json`) is **not verified** against the live Xero page, so "
            "filling is disabled. Launch the browser, log in, **Inspect page** and **Save discovery report**, check the "
            "report against the profile (README → First safe Xero discovery), then set `verified_against_live_page` to true."
        )

    st.subheader("1. Browser and login")
    b1, b2, b3 = st.columns(3)
    if b1.button("Launch Xero browser", type="primary"):
        if _attempt(ctx, "inspect", lambda: (controller.launch(), True)[1]):
            st.info("A Chromium window opened. Log in to Xero yourself (including MFA). Then return here.")
    if b2.button("Open timesheet page", disabled=not controller.worker.alive):
        _attempt(ctx, "inspect", controller.open_timesheet)
    if b3.button("Close browser", disabled=not controller.worker.alive):
        controller.worker.stop()
        st.rerun()
    if controller.worker.alive:
        url = _attempt(ctx, "inspect", controller.current_url)
        if url:
            st.caption(f"Browser is at: `{url}`")

    st.subheader("2. Inspect page")
    i1, i2 = st.columns(2)
    if i1.button("Inspect page", disabled=not controller.worker.alive):
        snap = _attempt(ctx, "inspect", controller.inspect)
        if snap:
            if snap.tracking_options:
                record_xero_tracking_options(ctx.db, snap.tracking_options)
            record_xero_run(ctx.db, "inspect", "succeeded" if snap.ok else "blocked", week_ending=snap.week_ending,
                            result=snap.to_dict(), message="; ".join(snap.issues) or None)
    if i2.button("Save discovery report", disabled=not controller.worker.alive):
        path = _attempt(ctx, "inspect", lambda: controller.discovery(ctx.settings.discovery_output_dir))
        if path:
            record_xero_run(ctx.db, "inspect", "succeeded", message=f"Discovery report saved to {path}")
            st.success(f"Saved `report.json` and `screenshot.png` to `{path}` (git-ignored; may contain personal data).")
    snap = controller.state.snapshot
    if snap:
        _snapshot_view(snap)

    st.subheader("3. Choose week")
    weeks = sorted({s.week_ending for s in weekly_segments(year, month, ctx.settings.xero_week_end_weekday)}
                   | {w for w in (snap.available_weeks if snap else []) if any((w - timedelta(days=i)) in in_month for i in range(7))})
    if weeks:
        default = weeks.index(snap.week_ending) if snap and snap.week_ending in weeks else 0
        target = st.selectbox("Week ending", weeks, index=default, format_func=lambda d: f"{d:%a %d %b %Y}")
        if st.button("Go to week", disabled=not controller.worker.alive):
            result = _attempt(ctx, "inspect", lambda: controller.select_week(target), week=target)
            if result:
                st.rerun()
        st.caption("Week options combine Xero's own week controls with a calendar-based estimate; Xero's displayed dates always win.")

    st.subheader("4. Preview proposed entries")
    if st.button("Preview entries for the displayed week", disabled=not (controller.worker.alive and snap)):
        dates = [d for d in snap.dates if d in in_month] if snap else []  # type: ignore[union-attr]
        entries, problems = ctx.allocation.approved_entries(dates)
        plan = _attempt(ctx, "preview", lambda: controller.preview(entries, problems, in_month),
                        week=snap.week_ending if snap else None)
        if plan:
            record_xero_run(ctx.db, "preview", "blocked" if plan.blockers else "succeeded",
                            week_ending=plan.week_ending, plan=plan.to_dict(), message="; ".join(plan.blockers) or None)
    plan = controller.state.plan
    if plan:
        st.caption(f"Plan `{plan.plan_hash}` · " + ", ".join(f"{ACTION_LABELS[k]}: {v}" for k, v in summarize_changes(plan).items()))
        for blocker in plan.blockers:
            st.error(blocker)
        for warning in plan.warnings:
            st.warning(warning)
        if plan.changes:
            st.dataframe(pd.DataFrame([
                {"Date": f"{c.work_date:%a %d %b}", "Project": c.project, "Action": ACTION_LABELS[c.action],
                 "Current": c.current_text or "", "New": c.new_text, "Minutes": c.minutes,
                 "Needs confirmation": c.requires_confirmation, "Note": c.note}
                for c in plan.changes
            ]), hide_index=True)
        else:
            st.info("No approved entries for the displayed dates.")

        st.subheader("5. Fill approved entries")
        confirmed: set[str] = set()
        for change in plan.confirmations_required:
            text = (f"Overwrite **{change.current_text}** with **{change.new_text}** for {change.project} on {change.work_date:%a %d %b}"
                    if change.action == "overwrite" else
                    f"Create a new Timesheets row for **{change.project}** and enter {change.new_text} on {change.work_date:%a %d %b}")
            if st.checkbox(text, key=f"confirm_{plan.plan_hash}_{change.change_id}"):
                confirmed.add(change.change_id)
        reviewed = st.checkbox("I reviewed the preview. Type these values into the Xero form (nothing is saved or submitted).",
                               key=f"reviewed_{plan.plan_hash}")
        can_fill = (profile.verified_against_live_page and not plan.blockers and reviewed and bool(plan.actionable)
                    and controller.worker.alive)
        if st.button("Fill approved entries", type="primary", disabled=not can_fill):
            result = _attempt(ctx, "fill", lambda: controller.fill(confirmed), week=plan.week_ending)
            if result:
                record_xero_run(ctx.db, "fill", "succeeded", week_ending=plan.week_ending, plan=plan.to_dict(),
                                result={"filled": result.filled, "read_back": result.read_back,
                                        "created_rows": result.created_rows}, confirmed=sorted(confirmed))
                st.success(f"Filled {len(result.filled)} cell(s). Now verify the entered values.")

        st.subheader("6. Verify entered values")
        if st.button("Verify entered values", disabled=not controller.worker.alive):
            verification = _attempt(ctx, "verify", controller.verify, week=plan.week_ending)
            if verification:
                record_xero_run(ctx.db, "verify", "succeeded" if verification.passed else "failed",
                                week_ending=plan.week_ending, plan=plan.to_dict(), result=verification.to_dict(),
                                message="; ".join(verification.mismatches) or None)
        verification = controller.state.verification
        if verification:
            if verification.passed:
                st.success(f"Verified {verification.checked_cells} cell(s), row totals, and daily totals.")
            for mismatch in verification.mismatches:
                st.error(mismatch)
            for warning in verification.warnings:
                st.warning(warning)

        st.subheader("7. Save draft (optional, explicit)")
        ready = bool(verification and verification.passed and verification.plan_hash == plan.plan_hash)
        if not ready:
            st.caption("Available only after a passing verification of the current plan.")
        phrase = st.text_input(f"Type {SAVE_DRAFT_CONFIRMATION} to enable", key=f"phrase_{plan.plan_hash}", disabled=not ready)
        agree = st.checkbox("I want to click Xero's Save Draft button now. I will review and submit in Xero myself.",
                            key=f"agree_{plan.plan_hash}", disabled=not ready)
        if st.button("Save Draft in Xero", disabled=not (ready and agree and phrase == SAVE_DRAFT_CONFIRMATION)):
            outcome = _attempt(ctx, "save_draft", lambda: controller.save_draft(phrase), week=plan.week_ending)
            if outcome:
                record_xero_run(ctx.db, "save_draft", "succeeded", week_ending=plan.week_ending, plan=plan.to_dict(),
                                result=outcome, message=outcome.get("confirmation_text") or "No confirmation text detected")
                st.success(f"Clicked '{outcome['clicked']}'. Xero said: {outcome.get('confirmation_text') or '(no message detected — check the page)'}")

    st.divider()
    with st.expander("Xero action history"):
        runs = recent_xero_runs(ctx.db)
        st.dataframe(pd.DataFrame(runs), hide_index=True) if runs else st.write("No actions yet.")
