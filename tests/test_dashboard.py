"""Smoke tests: every dashboard page renders without exceptions."""

from __future__ import annotations

import json

import pytest
from streamlit.testing.v1 import AppTest

from tests.conftest import MAPPING, ROOT


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps(MAPPING), encoding="utf-8")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "ui.db"))
    monkeypatch.setenv("PROJECT_MAPPING_FILE", str(mapping))
    monkeypatch.setenv("GOOGLE_TOKEN_FILE", str(tmp_path / "token.json"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.chdir(ROOT)


def _page_app(module: str):
    source = (
        "import importlib, sys\n"
        "sys.path.insert(0, '.')\n"
        "import streamlit as st\n"
        "st.session_state.setdefault('year', 2026)\n"
        "st.session_state.setdefault('month', 3)\n"
        f"importlib.import_module('{module}').render()\n"
    )
    return AppTest.from_string(source, default_timeout=60)


@pytest.mark.parametrize("module", ["ui.page_config", "ui.page_evidence", "ui.page_review", "ui.page_summary"])
def test_page_renders(module):
    at = _page_app(module).run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.title


def test_review_generate_proposals():
    at = _page_app("ui.page_review").run()
    at.button[0].click().run()  # Generate / refresh proposals
    assert not at.exception
    assert any("Proposals refreshed" in s.value for s in at.success)


def test_pages_render_with_seeded_data():
    from datetime import UTC, date, datetime

    from models.schemas import EvidenceIn, WorkdayExceptionIn
    from services.context import AppContext

    ctx = AppContext.create()
    ctx.evidence.ingest([
        EvidenceIn(source_type="calendar_event", source_id="primary:e1", dedupe_key="c:e1", calendar_id="primary",
                   calendar_name="Primary", occurred_at=datetime(2026, 3, 2, 0, 0, tzinfo=UTC),
                   ended_at=datetime(2026, 3, 2, 2, 0, tzinfo=UTC), activity_date=date(2026, 3, 2),
                   title="PAS MIS planning", response_status="accepted", url="https://calendar.example/e1"),
        EvidenceIn(source_type="github_commit", source_id="acme/web@1", dedupe_key="g:1", organization="acme",
                   repository="acme/web", occurred_at=datetime(2026, 3, 3, 1, 0, tzinfo=UTC),
                   activity_date=date(2026, 3, 3), title="Commit: unmapped work"),
    ])
    service = ctx.allocation
    service.generate_month(2026, 3)
    service.accept_proposals(date(2026, 3, 2))
    service.approve_day(date(2026, 3, 2))
    service.set_exception(WorkdayExceptionIn(work_date=date(2026, 3, 4), exception_type="annual_leave", description="Leave"))
    for module in ("ui.page_review", "ui.page_summary", "ui.page_evidence"):
        at = _page_app(module).run()
        assert not at.exception, (module, [e.value for e in at.exception])
    summary = _page_app("ui.page_summary").run()
    assert any("Not ready" in e.value for e in summary.error)


def test_full_app_entrypoint_renders():
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]


def test_config_page_renders_in_cloud_mode(monkeypatch):
    monkeypatch.setenv("CLOUD_DEPLOYMENT", "true")
    at = _page_app("ui.page_config").run()
    assert not at.exception, [e.value for e in at.exception]
    labels = [b.label for b in at.button]
    assert "Authorise Google Calendar" not in labels
    assert any("temporary disk" in w.value for w in at.warning)


@pytest.mark.parametrize("secrets", [
    {"GOOGLE_TOKEN_JSON": '{"token": "a", "refresh_token": "b"}'},
    {"GOOGLE_TOKEN_JSON": {"token": "a", "refresh_token": "b"}},
    {"google_token_json": '{"token": "a"}'},
    {"general": {"GOOGLE_TOKEN_JSON": '{"token": "a"}', "PATH": "/nope"}},
])
def test_google_token_found_in_any_secrets_layout(monkeypatch, secrets):
    import os

    monkeypatch.setenv("CLOUD_DEPLOYMENT", "true")
    monkeypatch.setenv("GOOGLE_TOKEN_JSON", "")  # registers cleanup of whatever the app exports
    path = os.environ["PATH"]
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60)
    at.secrets.update(secrets)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert os.environ.get("GOOGLE_TOKEN_JSON")
    assert os.environ["PATH"] == path  # only the app's own settings are lifted out of sections
