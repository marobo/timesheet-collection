"""Timesheet Assistant — Streamlit entry point.

Run with:  streamlit run app.py
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping

import streamlit as st

from core.settings import Settings, config_problems
from ui import page_config, page_evidence, page_review, page_summary
from ui.common import get_ctx, month_picker

st.set_page_config(page_title="Timesheet Assistant", page_icon="🗓️", layout="wide")


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


# Settings whose value may be written as a TOML table rather than a string.
_TABLE_VALUED_SETTINGS = {"GOOGLE_TOKEN_JSON"}


def _setting_names() -> set[str]:
    from pydantic import AliasChoices

    names: set[str] = set()
    for field_name, field in Settings.model_fields.items():
        names.add(field_name.upper())
        if isinstance(field.validation_alias, AliasChoices):
            names.update(str(choice).upper() for choice in field.validation_alias.choices)
    return names


def _env_value(value: object) -> str | None:
    if isinstance(value, Mapping):
        return json.dumps(_plain(value))
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    if isinstance(value, list):
        return ",".join(str(v) for v in value)
    return None


def secrets_as_env() -> dict[str, str]:
    """Streamlit secrets as environment variables for the settings loader.

    Keys may be in any case. ``GOOGLE_TOKEN_JSON`` may be a JSON string or a TOML
    table. Keys that ended up inside another ``[section]`` (TOML puts every line
    after a section header into that section) are found one level down too.
    """
    try:
        items = list(st.secrets.items())
    except Exception:  # noqa: BLE001 - no secrets file is normal for local runs
        return {}
    env: dict[str, str] = {}
    nested: dict[str, str] = {}
    for key, value in items:
        name = key.upper()
        if isinstance(value, Mapping) and name not in _TABLE_VALUED_SETTINGS:
            for inner_key, inner_value in value.items():
                inner = _env_value(inner_value)
                if inner is not None and str(inner_key).upper() in _setting_names():
                    nested.setdefault(str(inner_key).upper(), inner)
            continue
        text = _env_value(value)
        if text is not None:
            env[name] = text
    return {**nested, **env}


def export_secrets_to_env() -> None:
    """Copy secrets into the environment, and rebuild the session's settings when they change."""
    env = secrets_as_env()
    os.environ.update(env)
    fingerprint = hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()
    if st.session_state.get("_secrets_fingerprint") != fingerprint:
        st.session_state["_secrets_fingerprint"] = fingerprint
        st.session_state.pop("ctx", None)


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
