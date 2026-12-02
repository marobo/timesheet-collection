"""Xero Timesheet Assistant — Streamlit entry point.

Run with:  streamlit run app.py
"""

from __future__ import annotations

import streamlit as st

from core.settings import config_problems
from ui import page_config, page_evidence, page_review, page_summary, page_xero
from ui.common import get_ctx, month_picker

st.set_page_config(page_title="Xero Timesheet Assistant", page_icon="🗓️", layout="wide")


def main() -> None:
    try:
        ctx = get_ctx()
    except Exception as exc:  # noqa: BLE001 - show startup configuration problems clearly
        st.error(f"The application could not start: {exc}")
        st.info("Check `.env` against `.env.example` and that `config/project_mapping.json` is valid JSON.")
        st.stop()

    with st.sidebar:
        st.markdown("### Timesheet month")
        month_picker()
        errors = [p for p in config_problems(ctx.settings) if p.severity == "error"]
        st.caption(f"Timezone: {ctx.settings.app_timezone} · Workday: {ctx.settings.workday_minutes} min")
        if errors:
            st.error(f"{len(errors)} configuration error(s) — see Configuration.")
        st.caption("Never submits timesheets automatically.")

    pages = [
        st.Page(page_config.render, title="Configuration", icon="⚙️", url_path="configuration"),
        st.Page(page_evidence.render, title="Evidence", icon="🔎", url_path="evidence"),
        st.Page(page_review.render, title="Daily review", icon="📝", url_path="review", default=True),
        st.Page(page_summary.render, title="Monthly summary", icon="📊", url_path="summary"),
        st.Page(page_xero.render, title="Xero automation", icon="🧭", url_path="xero"),
    ]
    st.navigation(pages).run()


main()
