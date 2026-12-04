"""Timesheet Assistant — Streamlit entry point.

Run with:  streamlit run app.py
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

import streamlit as st

from core.settings import config_problems
from ui import page_config, page_evidence, page_review, page_summary
from ui.common import get_ctx, month_picker

st.set_page_config(page_title="Timesheet Assistant", page_icon="🗓️", layout="wide")


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def export_secrets_to_env() -> None:
    """Expose top-level Streamlit secrets as environment variables for the settings loader.

    Streamlit Community Cloud already does this for plain string values; this also
    covers a local ``.streamlit/secrets.toml`` and lets ``GOOGLE_TOKEN_JSON`` be
    written as a TOML table. Variables that are already set are left alone.
    """
    try:
        items = list(st.secrets.items())
    except Exception:  # noqa: BLE001 - no secrets file is normal for local runs
        return
    for key, value in items:
        name = key.upper()
        if name in os.environ:
            continue
        if isinstance(value, Mapping):
            os.environ[name] = json.dumps(_plain(value))
        elif isinstance(value, (str, int, float, bool)):
            os.environ[name] = str(value)
        elif isinstance(value, list):
            os.environ[name] = ",".join(str(v) for v in value)


def main() -> None:
    export_secrets_to_env()
    try:
        ctx = get_ctx()
    except Exception as exc:  # noqa: BLE001 - show startup configuration problems clearly
        st.error(f"The application could not start: {exc}")
        st.info(
            "Check `.env` (or the app's secrets) against `.env.example` and that `config/project_mapping.json` is valid JSON."
        )
        st.stop()

    with st.sidebar:
        st.markdown("### Timesheet month")
        month_picker()
        errors = [p for p in config_problems(ctx.settings) if p.severity == "error"]
        st.caption(f"Timezone: {ctx.settings.app_timezone} · Workday: {ctx.settings.workday_minutes} min")
        if errors:
            st.error(f"{len(errors)} configuration error(s) — see Configuration.")
        if ctx.settings.cloud_deployment:
            st.warning(
                "Hosted mode: data is erased when the app restarts. Download a backup on the Configuration page "
                "before you leave."
            )
        st.caption("Never submits timesheets automatically.")

    pages = [
        st.Page(page_config.render, title="Configuration", icon="⚙️", url_path="configuration"),
        st.Page(page_evidence.render, title="Evidence", icon="🔎", url_path="evidence"),
        st.Page(page_review.render, title="Daily review", icon="📝", url_path="review", default=True),
        st.Page(page_summary.render, title="Monthly summary", icon="📊", url_path="summary"),
    ]
    st.navigation(pages).run()


main()
