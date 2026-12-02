"""D. Monthly summary page."""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from core.timeutils import weekday_name
from services.evidence import unmapped_summary
from services.projects import discovered_xero_names
from services.validation import summarize_month, validate_month
from ui.common import get_ctx, hm, month_range, selected_month


def render() -> None:
    ctx = get_ctx()
    service = ctx.allocation
    year, month = selected_month()
    st.title(f"Monthly summary — {date(year, month, 1):%B %Y}")

    view = service.month_view(year, month)
    records = [item["record"] for item in view]
    per_day, month_issues = validate_month(
        records, valid_projects=service.active_project_names(), xero_projects=discovered_xero_names(ctx.db),
        hours=ctx.hours, workday_minutes=ctx.settings.workday_minutes,
    )
    summary = summarize_month(records, per_day, month_issues)

    if summary.ready_for_xero:
        st.success("✅ Ready for Xero entry: every day that needs entry is approved and passes validation.")
    else:
        st.error("⛔ Not ready for Xero entry.")
        with st.expander(f"{len(summary.blocking_reasons)} reason(s)"):
            for reason in summary.blocking_reasons:
                st.write(f"- {reason}")

    c = st.columns(5)
    c[0].metric("Total confirmed", hm(summary.total_minutes), f"{summary.total_minutes / 60:.2f} h", delta_color="off")
    c[1].metric("Validated days", summary.validated_days)
    c[2].metric("Awaiting review", summary.awaiting_review_days)
    c[3].metric("Exception days", summary.exception_days)
    c[4].metric("Days with errors", summary.error_days)

    st.subheader("Totals by project")
    if summary.totals_by_project:
        frame = pd.DataFrame(
            [{"Project": p, "Minutes": m, "Hours (h m)": hm(m), "Decimal hours": ctx.hours.format_minutes(m).text}
             for p, m in summary.totals_by_project.items()]
        )
        st.dataframe(frame, hide_index=True)
        st.bar_chart(frame, x="Project", y="Minutes", horizontal=True)
    else:
        st.info("No confirmed minutes yet.")

    st.subheader("Totals by date")
    by_date = pd.DataFrame([
        {
            "Date": item["record"].work_date.isoformat(),
            "Weekday": weekday_name(item["record"].work_date),
            "Day type": item["record"].day_type,
            "Status": item["day"]["status"],
            "Confirmed": hm(summary.totals_by_date.get(item["record"].work_date, 0)),
            "Expected": hm(item["record"].expected_minutes),
            "Errors": sum(1 for i in item["issues"] if i.severity == "error"),
            **{l.project: l.minutes for l in item["record"].lines},
        }
        for item in view
    ])
    st.dataframe(by_date, hide_index=True)
    st.download_button("Download CSV", by_date.to_csv(index=False), file_name=f"timesheet-{year}-{month:02d}.csv")

    st.subheader("Unmapped evidence")
    start, end = month_range()
    unmapped = unmapped_summary(ctx.db, start, end)
    col1, col2 = st.columns(2)
    with col1:
        st.markdown("**GitHub repositories without a project**")
        if unmapped["repositories"]:
            st.dataframe(pd.DataFrame(unmapped["repositories"]), hide_index=True)
        else:
            st.write("None.")
    with col2:
        st.markdown("**Calendar events without a project**")
        if unmapped["calendar_events"]:
            st.dataframe(pd.DataFrame(unmapped["calendar_events"])[["activity_date", "title", "classification_reason", "url"]],
                         hide_index=True, column_config={"url": st.column_config.LinkColumn(display_text="open")})
        else:
            st.write("None.")
