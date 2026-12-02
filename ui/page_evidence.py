"""B. Evidence collection page."""

from __future__ import annotations

import json
from collections import defaultdict

import pandas as pd
import streamlit as st

from core.mapping import UNMAPPED
from core.timeutils import parse_iso_datetime
from services.collection import recent_runs, run_calendar_collection, run_github_collection
from services.evidence import find_overlaps, list_evidence
from ui.common import CONFIDENCE_ICONS, get_ctx, month_range, safe_message, show_config_status

SOURCES = {
    "github_commit": "Commit",
    "github_pull_request": "Pull request",
    "github_review": "Review",
    "github_issue": "Issue",
    "github_issue_comment": "Issue comment",
    "calendar_event": "Calendar event",
}


def _run(label: str, fn, ctx, start, end) -> None:
    with st.status(label, expanded=True) as status:
        bar = st.progress(0.0)
        line = st.empty()

        def progress(message: str, fraction: float | None) -> None:
            line.write(message)
            if fraction is not None:
                bar.progress(min(max(fraction, 0.0), 1.0))

        outcome = fn(ctx, start, end, progress)
        for issue in outcome.issues:
            (st.error if issue.severity == "error" else st.warning)(f"{issue.scope}: {safe_message(ctx, issue.message)}")
        state = {"succeeded": "complete", "partial": "complete", "failed": "error"}[outcome.status]
        status.update(
            label=f"{label}: {outcome.status} — {outcome.ingest.new} new, {outcome.ingest.updated} updated, "
                  f"{outcome.ingest.unchanged} unchanged",
            state=state,
        )


def render() -> None:
    ctx = get_ctx()
    st.title("Evidence collection")
    show_config_status(ctx)
    m_start, m_end = month_range()
    c1, c2 = st.columns(2)
    start = c1.date_input("From", m_start)
    end = c2.date_input("To", m_end)
    st.caption("Repeated collections update existing records by source ID; they never create duplicates.")

    b1, b2 = st.columns(2)
    if b1.button("Collect GitHub activity", type="primary", disabled=not ctx.settings.has_github_token):
        _run("GitHub collection", run_github_collection, ctx, start, end)
    if b2.button("Collect Calendar events", type="primary", disabled=not ctx.settings.google_token_file.exists()):
        _run("Calendar collection", run_calendar_collection, ctx, start, end)
    if not ctx.settings.google_token_file.exists():
        st.caption("Authorise Google Calendar on the Configuration page first.")

    with st.expander("Collection history"):
        runs = recent_runs(ctx)
        if runs:
            frame = pd.DataFrame(runs)
            frame["errors"] = frame["errors_json"].map(lambda j: "; ".join(e["message"] for e in json.loads(j)))
            st.dataframe(frame[["id", "source", "status", "period_start", "period_end", "records_seen", "records_new",
                                "records_updated", "errors", "started_at", "finished_at"]], hide_index=True)
        else:
            st.write("No collections yet.")

    st.subheader("Collected records")
    projects = [UNMAPPED] + ctx.mapping.project_names(active_only=False)
    f1, f2, f3 = st.columns(3)
    project = f1.selectbox("Project", ["All"] + projects)
    sources = f2.multiselect("Source", list(SOURCES), format_func=SOURCES.get)
    confidence = f3.multiselect("Confidence", ["high", "medium", "low"])
    show_excluded = st.toggle("Show excluded / duplicate records", value=False)
    rows = list_evidence(ctx.db, start, end, source_types=sources or None,
                         project=None if project == "All" else project, confidence=confidence or None)
    if not show_excluded:
        rows = [r for r in rows if not r["excluded_reason"] and r["duplicate_of"] is None]
    if not rows:
        st.info("No records for these filters.")
        return
    frame = pd.DataFrame([
        {
            "ID": r["id"],
            "Date": r["activity_date"],
            "Time": parse_iso_datetime(r["occurred_at"]).astimezone(ctx.tz).strftime("%H:%M") if not r["all_day"] else "all day",
            "Minutes": r["duration_minutes"],
            "Source": SOURCES.get(r["source_type"], r["source_type"]),
            "Where": r["repository"] or r["calendar_name"],
            "Title": r["title"],
            "Project": r["project_name"],
            "Classification": r["classification"],
            "Confidence": CONFIDENCE_ICONS.get(r["confidence"]),
            "Reason": r["classification_reason"],
            "Response": r["response_status"],
            "Excluded": r["excluded_reason"] or ("duplicate" if r["duplicate_of"] else ""),
            "Review": r["review_status"],
            "Link": r["url"],
        }
        for r in rows
    ])
    st.dataframe(frame, hide_index=True, column_config={"Link": st.column_config.LinkColumn("Link", display_text="open")})
    st.caption(f"{len(frame)} record(s). Activity is evidence of *which* project was worked on, not of how long.")

    overlaps_by_day = defaultdict(list)
    events = [r for r in rows if r["source_type"] == "calendar_event" and r["ended_at"] and not r["all_day"]
              and not r["excluded_reason"] and r["duplicate_of"] is None]
    for day in sorted({r["activity_date"] for r in events}):
        day_events = [(r["title"], parse_iso_datetime(r["occurred_at"]), parse_iso_datetime(r["ended_at"]))
                      for r in events if r["activity_date"] == day]
        overlaps_by_day[day] = find_overlaps(day_events)
    overlap_rows = [{"Date": d, "Event A": o.first_id, "Event B": o.second_id, "Overlap (min)": o.minutes}
                    for d, items in overlaps_by_day.items() for o in items]
    if overlap_rows:
        with st.expander(f"{len(overlap_rows)} overlapping calendar event pair(s) — counted once in proposals"):
            st.dataframe(pd.DataFrame(overlap_rows), hide_index=True)

    st.subheader("Review a record")
    with st.form("review"):
        ids = frame["ID"].tolist()
        record_id = st.selectbox("Record", ids, format_func=lambda i: f"#{i} · {frame.set_index('ID').loc[i, 'Title']}")
        assign = st.selectbox("Assign project", ["(keep current)"] + projects)
        status = st.radio("Review status", ["accepted", "rejected", "pending"], horizontal=True)
        if st.form_submit_button("Save review"):
            try:
                ctx.evidence.set_review(int(record_id), status, None if assign == "(keep current)" else assign)
                st.success("Saved. Regenerate proposals on the review page to use this change.")
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
