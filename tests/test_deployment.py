"""Hosted-deployment support: secrets-supplied Google token, cloud mode, backup/restore."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime

import pytest

from collectors.google_calendar import GoogleCalendarAuthError, load_credentials
from core.settings import Settings, config_problems
from models.database import init_database
from models.schemas import EvidenceIn
from services.collection import calendar_collector
from services.context import AppContext

TOKEN_INFO = {
    "token": "ya29.access-token-value",
    "refresh_token": "1//refresh-token-value-0123456789",
    "token_uri": "https://oauth2.googleapis.com/token",
    "client_id": "client.apps.googleusercontent.com",
    "client_secret": "client-secret-value",
    "expiry": "2099-01-01T00:00:00Z",
    "scopes": [
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events.readonly",
    ],
}


def test_token_json_seeds_token_file(tmp_path):
    token_file = tmp_path / "secrets" / "google_token.json"
    creds = load_credentials(None, token_file, interactive=False, token_json=json.dumps(TOKEN_INFO))
    assert creds.refresh_token == TOKEN_INFO["refresh_token"]
    assert token_file.is_file() and (token_file.stat().st_mode & 0o777) == 0o600


def test_cloud_mode_never_starts_browser_flow(settings):
    cloud = settings.model_copy(update={"cloud_deployment": True})
    ctx = AppContext.create(settings=cloud)
    with pytest.raises(GoogleCalendarAuthError):
        calendar_collector(ctx, interactive=True)


def test_google_token_secrets_are_redacted_and_validated(tmp_path):
    s = Settings(_env_file=None, google_token_json=json.dumps(TOKEN_INFO))
    assert TOKEN_INFO["refresh_token"] in s.secret_values()
    assert TOKEN_INFO["client_secret"] in s.secret_values()
    assert TOKEN_INFO["refresh_token"] not in repr(s)
    assert not [p for p in config_problems(s) if p.area == "Google Calendar"]

    bad = Settings(_env_file=None, google_token_json="{not json")
    assert any("not valid JSON" in p.message for p in config_problems(bad))

    cloud = Settings(_env_file=None, cloud_deployment=True)
    assert any("GOOGLE_TOKEN_JSON" in p.message for p in config_problems(cloud))


def test_backup_and_restore_round_trip(ctx, tmp_path):
    ctx.evidence.ingest([
        EvidenceIn(source_type="github_commit", source_id="acme/pas-mis@1", dedupe_key="g:1", organization="acme",
                   repository="acme/pas-mis", occurred_at=datetime(2026, 3, 3, 1, 0, tzinfo=UTC),
                   activity_date=date(2026, 3, 3), title="Commit: work"),
    ])
    backup = ctx.db.backup_bytes()
    assert backup.startswith(b"SQLite format 3\x00")

    fresh = init_database(tmp_path / "fresh.db")
    assert fresh.query("SELECT COUNT(*) AS n FROM evidence_records")[0]["n"] == 0
    fresh.restore_bytes(backup)
    assert fresh.query("SELECT COUNT(*) AS n FROM evidence_records")[0]["n"] == 1
    assert fresh.audit_log("database")[0]["action"] == "restored"


def test_restore_rejects_foreign_files(ctx, tmp_path):
    with pytest.raises(ValueError, match="Not a SQLite"):
        ctx.db.restore_bytes(b"hello")
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="not a Timesheet Assistant"):
        ctx.db.restore_bytes(other.read_bytes())
