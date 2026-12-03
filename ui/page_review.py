"""C. Daily allocation review page."""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from core.timeutils import weekday_name
from models.schemas import EXCEPTION_DEFAULT_MINUTES, EXCEPTION_LABELS, WorkdayExceptionIn
from services.allocation import ApprovalError
from services.evidence import list_evidence
from services.validation import has_errors
from ui.common import CONFIDENCE_ICONS, STATUS_ICONS, STATUS_LABELS, get_ctx, hm, selected_month, show_config_status


def _flat_rows(view: list[dict]) -> list[dict]:
    rows = []
    for item in view:
        day, record = item["day"], item["record"]
        total = sum(l.minutes for l in record.lines if isinstance(l.minutes, int))
        errors = "; ".join(i.message for i in item["issues"] if i.severity == "error")
        base = {
            "Date": day["work_date"],
            "Weekday": weekday_name(record.work_date)[:3],
            "Day type": day["day_type"],
            "Status": f"{STATUS_ICONS[day['status']]} {STATUS_LABELS[day['status']]}",
            "Daily total": hm(total),
            "Expected": hm(record.expected_minutes),
            "Remaining": record.expected_minutes - total,
            "Validation errors": errors,
        }
        if not item["lines"]:
            rows.append({**base, "Project": "", "Proposed": None, "Confirmed (min)": None, "Confirmed": "",
                         "Confidence": "", "Evidence": "; ".join(item["notes"]), "Note": "", "_line": False})
        for line in item["lines"]:
            rows.append({
                **base,
                "Project": line["project"],
                "Proposed": hm(line["proposed_minutes"]) if line["proposed_minutes"] is not None else "unknown",
                "Confirmed (min)": line["confirmed_minutes"],
                "Confirmed": hm(line["confirmed_minutes"]),
                "Confidence": CONFIDENCE_ICONS.get(line["confidence"]),
                "Evidence": line["evidence_summary"] or line["basis"] or "",
                "Note": line["note"] or "",
                "_line": True,
            })
    return rows


def render() -> None:
    ctx = get_ctx()
    service = ctx.allocation
    year, month = selected_month()
    st.title(f"Daily allocation review — {date(year, month, 1):%B %Y}")
    show_config_status(ctx)

    c1, c2 = st.columns([1, 2])
    if c1.button("Generate / refresh proposals", type="primary"):
        result = service.generate_month(year, month)
        msg = f"Proposals refreshed for {result.days} day(s)."
        if result.skipped_approved:
            msg += f" {len(result.skipped_approved)} approved day(s) were left untouched."
        st.success(msg)
    c2.caption("Proposals never overwrite confirmed minutes. Only **confirmed** minutes are validated, approved, and "
               "entered into your timesheet. Proposed time is an evidence-based estimate, not a record of work.")

    view = service.month_view(year, month)
    rows = _flat_rows(view)
    frame = pd.DataFrame(rows)

    f1, f2, f3 = st.columns(3)
    project_filter = f1.multiselect("Project", sorted({r["Project"] for r in rows if r["Project"]}))
    status_filter = f2.multiselect("Status", list(STATUS_LABELS.values()))
    hide_weekends = f3.toggle("Hide weekends without entries", value=True)
    if project_filter:
        frame = frame[frame["Project"].isin(project_filter)]
    if status_filter:
        frame = frame[frame["Status"].str.contains("|".join(status_filter))]
    if hide_weekends:
        frame = frame[~((frame["Day type"] == "weekend") & (~frame["_line"]))]

    st.subheader("Month at a glance")
    st.caption("Edit **Confirmed (min)** and **Note** inline, then click *Save edits*. Editing an approved day revokes its approval.")
    editable = frame.drop(columns=["_line"]).reset_index(drop=True)
    edited = st.data_editor(
        editable,
        key=f"review_editor_{year}_{month}",
        hide_index=True,
        disabled=[c for c in editable.columns if c not in {"Confirmed (min)", "Note"}],
        column_config={
            "Confirmed (min)": st.column_config.NumberColumn("Confirmed (min)", min_value=0, max_value=1440, step=1, format="%d"),
            "Remaining": st.column_config.NumberColumn("Remaining (min)", format="%d"),
            "Evidence": st.column_config.TextColumn("Evidence summary", width="large"),
            "Validation errors": st.column_config.TextColumn("Validation errors", width="large"),
        },
    )
    if st.button("Save edits"):
        changes = 0
        for (_, before), (_, after) in zip(editable.iterrows(), edited.iterrows(), strict=True):
            if not before["Project"]:
                continue
            new_value = after["Confirmed (min)"]
            new_minutes = None if pd.isna(new_value) else int(new_value)
            old_minutes = None if pd.isna(before["Confirmed (min)"]) else int(before["Confirmed (min)"])
            note_changed = (after["Note"] or "") != (before["Note"] or "")
            if new_minutes != old_minutes or note_changed:
                if new_value is not None and not pd.isna(new_value) and float(new_value) != int(new_value):
                    st.error(f"{before['Date']} {before['Project']}: minutes must be whole numbers.")
                    continue
                service.set_confirmed(date.fromisoformat(before["Date"]), before["Project"], new_minutes,
                                      after["Note"] if note_changed else None)
                changes += 1
        st.success(f"Saved {changes} change(s).")
        st.rerun()

    st.divider()
    st.subheader("Day detail")
    days = [item["record"].work_date for item in view]
    default_day = next((item["record"].work_date for item in view if has_errors(item["issues"])
                        and item["record"].day_type != "weekend"), days[0])
    work_date = st.selectbox("Date", days, index=days.index(default_day),
                             format_func=lambda d: f"{d:%a %d %b}  {STATUS_ICONS[next(i['day']['status'] for i in view if i['record'].work_date == d)]}")
    item = next(i for i in view if i["record"].work_date == work_date)
    record = item["record"]
    total = sum(l.minutes for l in record.lines if isinstance(l.minutes, int))

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Day type", record.day_type.title())
    m2.metric("Expected", hm(record.expected_minutes))
    m3.metric("Confirmed total", hm(total))
    m4.metric("Remaining", hm(record.expected_minutes - total))
    if record.exception_type:
        st.info(f"Exception: **{EXCEPTION_LABELS[record.exception_type]}** — {record.exception_description}")
    for note in item["notes"]:
        st.caption(f"ℹ️ {note}")
    for issue in item["issues"]:
        (st.error if issue.severity == "error" else st.warning)(issue.message)

    a1, a2, a3 = st.columns(3)
    if a1.button("Accept proposed minutes as confirmed", help="Copies proposals into confirmed values where not yet confirmed."):
        st.success(f"{service.accept_proposals(work_date)} value(s) confirmed.")
        st.rerun()
    if item["day"]["status"] == "approved":
        if a2.button("Revoke approval"):
            service.revoke_approval(work_date)
            st.rerun()
    elif a2.button("Approve this day", type="primary", disabled=has_errors(item["issues"])):
        try:
            service.approve_day(work_date)
            st.success("Approved.")
            st.rerun()
        except ApprovalError as exc:
            st.error(str(exc))
    approvable = [i["record"].work_date for i in view if i["day"]["status"] != "approved"
                  and not has_errors(i["issues"]) and (i["record"].requires_entry or i["record"].day_type == "exception")]
    with a3.popover(f"Approve all valid days ({len(approvable)})", disabled=not approvable):
        st.write(", ".join(f"{d:%a %d}" for d in approvable))
        if st.checkbox("I have reviewed these days and confirm the allocations") and st.button("Approve listed days"):
            for d in approvable:
                service.approve_day(d)
            st.rerun()

    with st.expander("Add a project manually"):
        with st.form(f"add_{work_date}"):
            project = st.selectbox("Project", sorted(service.active_project_names() - {l.project for l in record.lines}))
            minutes = st.number_input("Minutes", min_value=0, max_value=1440, step=5, value=max(record.expected_minutes - total, 0))
            note = st.text_input("Note (what was done)")
            if st.form_submit_button("Add") and project:
                try:
                    service.add_manual_project(work_date, project, int(minutes), note or None)
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))
        removable = [l.project for l in record.lines]
        if removable:
            to_remove = st.selectbox("Remove project from this day", removable)
            if st.button("Remove"):
                service.remove_project(work_date, to_remove)
                st.rerun()

    with st.expander("Leave, holidays, and exceptions"):
        with st.form(f"exc_{work_date}"):
            kind = st.selectbox("Type", list(EXCEPTION_LABELS), format_func=EXCEPTION_LABELS.get,
                                index=list(EXCEPTION_LABELS).index(record.exception_type) if record.exception_type else 0)
            default = EXCEPTION_DEFAULT_MINUTES[kind]
            expected = st.number_input("Expected timesheet minutes for this day", min_value=0, max_value=1440, step=5,
                                       value=record.expected_minutes if record.exception_type else (default or 0),
                                       help="Leave and public holidays default to 0 (not entered on the Timesheets rate).")
            description = st.text_input("Description (required)", record.exception_description or "")
            if st.form_submit_button("Save exception"):
                try:
                    service.set_exception(WorkdayExceptionIn(work_date=work_date, exception_type=kind,
                                                             expected_minutes=int(expected), description=description))
                    st.rerun()
                except ValueError as exc:
                    st.error(str(exc))
        if record.exception_type and st.button("Remove exception"):
            service.clear_exception(work_date)
            st.rerun()

    with st.expander("Evidence for this day"):
        evidence = list_evidence(ctx.db, work_date, work_date)
        if evidence:
            st.dataframe(
                pd.DataFrame([{"Source": e["source_type"], "Title": e["title"], "Project": e["project_name"],
                               "Minutes": e["duration_minutes"], "Excluded": e["excluded_reason"] or "",
                               "Confidence": e["confidence"], "Link": e["url"]} for e in evidence]),
                hide_index=True, column_config={"Link": st.column_config.LinkColumn(display_text="open")},
            )
        else:
            st.write("No evidence collected for this day.")
