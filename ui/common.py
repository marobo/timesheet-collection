"""Shared dashboard helpers: context, month selection, and formatting."""

from __future__ import annotations

from datetime import date

import streamlit as st

from core.redaction import redact
from core.settings import config_problems
from core.timeutils import format_minutes, month_dates
from services.context import AppContext
from services.xero_browser import BrowserWorker, XeroAutomationController

STATUS_LABELS = {"needs_review": "Needs review", "edited": "Edited", "approved": "Approved"}
STATUS_ICONS = {"needs_review": "🟡", "edited": "🟠", "approved": "🟢"}
CONFIDENCE_ICONS = {"high": "●●●", "medium": "●●○", "low": "●○○", None: "—"}


def get_ctx() -> AppContext:
    if "ctx" not in st.session_state:
        st.session_state.ctx = AppContext.create()
    return st.session_state.ctx


def reload_ctx() -> AppContext:
    st.session_state.pop("ctx", None)
    return get_ctx()


def selected_month() -> tuple[int, int]:
    today = date.today()
    return st.session_state.get("year", today.year), st.session_state.get("month", today.month)


def month_range() -> tuple[date, date]:
    days = month_dates(*selected_month())
    return days[0], days[-1]


def month_picker() -> None:
    today = date.today()
    st.session_state.setdefault("year", today.year)
    st.session_state.setdefault("month", today.month)
    col1, col2 = st.columns(2)
    col1.selectbox("Year", list(range(today.year - 3, today.year + 2)), key="year")
    col2.selectbox("Month", list(range(1, 13)), key="month", format_func=lambda m: date(2000, m, 1).strftime("%B"))


def safe_message(ctx: AppContext, text: object) -> str:
    return redact(str(text), ctx.settings.secret_values())


def show_config_status(ctx: AppContext) -> None:
    problems = config_problems(ctx.settings)
    errors = [p for p in problems if p.severity == "error"]
    if errors:
        st.error("Configuration errors:\n\n" + "\n".join(f"- **{p.area}**: {p.message}" for p in errors))
    warnings = [p for p in problems if p.severity == "warning"]
    if warnings:
        with st.expander(f"{len(warnings)} configuration warning(s)"):
            for p in warnings:
                st.warning(f"**{p.area}**: {p.message}")


def hm(minutes: int | None) -> str:
    return format_minutes(minutes)


@st.cache_resource
def xero_worker() -> BrowserWorker:
    ctx = get_ctx()
    profile_dir = ctx.settings.browser_profile_dir if ctx.settings.xero_persist_browser_profile else None
    return BrowserWorker(headless=False, profile_dir=profile_dir)


def xero_controller() -> XeroAutomationController:
    ctx = get_ctx()
    if "xero_controller" not in st.session_state:
        st.session_state.xero_controller = XeroAutomationController(
            xero_worker(), ctx.selector_profile(), ctx.hours, timesheet_url=ctx.settings.xero_timesheet_url
        )
    controller: XeroAutomationController = st.session_state.xero_controller
    controller.profile = ctx.selector_profile()
    controller.hours = ctx.hours
    return controller
