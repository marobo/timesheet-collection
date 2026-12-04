"""A. Configuration page."""

from __future__ import annotations

import json
from datetime import date
from zoneinfo import available_timezones

import pandas as pd
import streamlit as st

from collectors.github import GitHubClient, GitHubCollector, GitHubError
from collectors.google_calendar import GoogleCalendarError, revoke_local_token
from core.mapping import ProjectMappingConfig, ProjectMappingEntry
from services.collection import calendar_collector
from services.context import AppContext
from ui.common import get_ctx, reload_ctx, safe_message, selected_month, show_config_status


def _split(text: str) -> list[str]:
    return [part.strip() for part in (text or "").split(",") if part.strip()]


def render() -> None:
    ctx = get_ctx()
    st.title("Configuration")
    show_config_status(ctx)

    year, month = selected_month()
    st.caption(f"Timesheet month: **{date(year, month, 1):%B %Y}** (change it in the sidebar).")

    st.subheader("GitHub (organization repositories, read-only)")
    s = ctx.settings
    st.caption(
        "The token is read only from `GITHUB_TOKEN` in `.env` (or the app's secrets) and is never shown or stored in the database. "
        f"Token configured: **{'yes' if s.has_github_token else 'no'}**."
    )
    with st.form("github"):
        orgs = st.text_input("Organizations (comma-separated)", ", ".join(s.github_organizations))
        username = st.text_input("Expected GitHub username (optional cross-check)", s.github_username or "")
        include_issues = st.checkbox("Include issues and issue comments", s.github_include_issues)
        if st.form_submit_button("Save GitHub settings", type="primary"):
            ctx.db.set_app_setting("github_organizations", _split(orgs))
            ctx.db.set_app_setting("github_username", username.strip() or None)
            ctx.db.set_app_setting("github_include_issues", include_issues)
            reload_ctx()
            st.success("Saved.")
            st.rerun()
    if st.button("Test GitHub connection", disabled=not s.has_github_token):
        try:
            client = GitHubClient(s.github_token.get_secret_value(), api_url=s.github_api_url,  # type: ignore[union-attr]
                                  max_rate_limit_wait=0)
            info = GitHubCollector(client, s.github_organizations, ctx.tz).test_connection()
            st.success(f"Authenticated as **{info['login']}**.")
            for org, status in info["organizations"].items():
                (st.success if status == "accessible" else st.error)(f"{org}: {safe_message(ctx, status)}")
        except GitHubError as exc:
            st.error(safe_message(ctx, exc))

    st.subheader("Google Calendar (OAuth, read-only)")
    has_token = s.google_token_file.exists() or s.has_google_token_json
    if s.cloud_deployment:
        st.caption(
            "Hosted mode: the browser consent flow is unavailable here. Authorise once on your own machine, then "
            "paste the contents of `secrets/google_token.json` into the app's secrets as `GOOGLE_TOKEN_JSON`. "
            f"Token supplied: **{'yes' if s.has_google_token_json else 'no'}**."
        )
    else:
        st.caption(
            f"Client file: `{s.google_oauth_client_file or 'not set'}` · Token file: `{s.google_token_file}` "
            f"({'present' if s.google_token_file.exists() else 'not yet authorised'})"
        )
    col1, col2, col3 = st.columns(3)
    if not s.cloud_deployment and col1.button("Authorise Google Calendar"):
        try:
            with st.spinner("Complete the consent screen in the browser window that opened…"):
                calendars = calendar_collector(ctx, interactive=True).list_calendars()
            st.session_state.calendars = calendars
            st.success("Authorised.")
        except (GoogleCalendarError, Exception) as exc:  # noqa: BLE001
            st.error(safe_message(ctx, exc))
    if col2.button("Load calendar list", disabled=not has_token):
        try:
            st.session_state.calendars = calendar_collector(ctx).list_calendars()
        except Exception as exc:  # noqa: BLE001
            st.error(safe_message(ctx, exc))
    if not s.cloud_deployment and col3.button("Forget local Google token", disabled=not s.google_token_file.exists()):
        revoke_local_token(s.google_token_file)
        st.info("Local token removed. You can also revoke access at https://myaccount.google.com/permissions.")
    calendars = st.session_state.get("calendars")
    if calendars:
        options = {c["id"]: f"{c['summary']}{' (primary)' if c['primary'] else ''}" for c in calendars}
        current = [c for c in s.google_calendar_ids if c in options] or [c["id"] for c in calendars if c["primary"]]
        chosen = st.multiselect("Calendars to collect", list(options), current, format_func=options.get)
        if st.button("Save calendar selection", type="primary"):
            ctx.db.set_app_setting("google_calendar_ids", chosen)
            reload_ctx()
            st.success("Saved.")
    else:
        st.write("Selected calendars:", ", ".join(s.google_calendar_ids) or "none")

    st.subheader("Timezone")
    zones = sorted(available_timezones())
    tz = st.selectbox("Timezone for date grouping and display", zones, zones.index(s.app_timezone))
    if tz != s.app_timezone and st.button("Save timezone"):
        ctx.db.set_app_setting("app_timezone", tz)
        reload_ctx()
        st.rerun()

    st.subheader("Project mappings")
    st.caption(
        "Each payroll tracking category is a project. Repository patterns accept `org/repo`, `repo`, or wildcards "
        "(`org/achieve-*`). Keywords match whole words in calendar titles (descriptions count as low confidence). "
        "Evidence matching several projects is left for manual review."
    )
    frame = pd.DataFrame(
        [
            {
                "name": p.name,
                "github_repositories": ", ".join(p.github_repositories),
                "calendar_keywords": ", ".join(p.calendar_keywords),
                "aliases": ", ".join(p.aliases),
                "active": p.active,
            }
            for p in ctx.mapping.projects
        ],
        columns=["name", "github_repositories", "calendar_keywords", "aliases", "active"],
    )
    edited = st.data_editor(
        frame,
        num_rows="dynamic",
        key="mapping_editor",
        column_config={
            "name": st.column_config.TextColumn("Project / tracking category (exact)", required=True, width="large"),
            "github_repositories": st.column_config.TextColumn("GitHub repositories"),
            "calendar_keywords": st.column_config.TextColumn("Calendar keywords"),
            "aliases": st.column_config.TextColumn("Aliases"),
            "active": st.column_config.CheckboxColumn("Active", default=True),
        },
        hide_index=True,
    )
    if st.button("Save mappings", type="primary"):
        try:
            entries = [
                ProjectMappingEntry(
                    name=str(row["name"]),
                    github_repositories=_split(row["github_repositories"] or ""),
                    calendar_keywords=_split(row["calendar_keywords"] or ""),
                    aliases=_split(row["aliases"] or ""),
                    active=bool(row["active"]) if pd.notna(row["active"]) else True,
                )
                for _, row in edited.iterrows()
                if pd.notna(row["name"]) and str(row["name"]).strip()
            ]
            changed = ctx.update_mapping(ProjectMappingConfig(projects=entries))
            st.success(f"Mappings saved. {changed} evidence record(s) reclassified. Regenerate proposals on the review page.")
        except ValueError as exc:
            st.error(f"Mapping not saved: {exc}")
    if s.cloud_deployment:
        st.info(
            "Mapping changes saved here are lost when the hosted app restarts. Download the mapping and commit it "
            "to `config/project_mapping.json` in the repository to keep it."
        )
    st.download_button(
        "Download project_mapping.json",
        json.dumps(ctx.mapping.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        file_name="project_mapping.json",
        mime="application/json",
    )
    shared = ctx.mapping.shared_keywords()
    if shared:
        st.warning("Keywords shared by several projects (matches will be ambiguous): "
                   + "; ".join(f"`{k}` → {', '.join(v)}" for k, v in shared.items()))

    st.subheader("Schedule and hours format")
    st.markdown(
        f"- Normal working day: **{s.workday_minutes} minutes** (Monday–Friday)\n"
        f"- Hours format: **{s.hours_format}**"
        + (f" with {s.hours_decimal_places} decimal places" if s.hours_format == "decimal" else "")
        + f"\n- Rounding strategy: **{s.hours_rounding_strategy}**\n"
        f"- Week ends on weekday index **{s.week_end_weekday}** (0 = Monday)\n"
        "\nThese are set in `.env` or the app's secrets (see README)."
    )

    _render_backup(ctx)


def _render_backup(ctx: AppContext) -> None:
    st.subheader("Data backup")
    if ctx.settings.cloud_deployment:
        st.warning(
            "Hosted mode: the database is stored on temporary disk and is erased whenever the app restarts or is "
            "redeployed. Download a backup after each working session and restore it when you return."
        )
    else:
        st.caption(f"Database: `{ctx.settings.database_path}`")
    st.download_button(
        "Download database backup",
        ctx.db.backup_bytes(),
        file_name=f"timesheet-{date.today():%Y%m%d}.db",
        mime="application/octet-stream",
        on_click="ignore",
    )
    upload = st.file_uploader("Restore from a backup (replaces all current data)", type=["db"], key="restore_upload")
    if upload is not None and st.button("Restore this backup", type="primary"):
        try:
            ctx.db.restore_bytes(upload.getvalue())
        except ValueError as exc:
            st.error(f"Backup not restored: {exc}")
        else:
            reload_ctx()
            st.success("Backup restored.")
