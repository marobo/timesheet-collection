from __future__ import annotations

import logging

import pytest

from core.redaction import RedactingFilter, redact
from core.settings import Settings, config_problems, load_settings
from models.database import init_database

TOKEN = "ghp_testtoken0123456789abcdefghijkl"


def test_csv_lists_weekday_and_paths(tmp_path):
    s = Settings(_env_file=None, github_organizations="acme, acme-labs ,", google_calendar_ids="primary,team",
                 week_end_weekday="sunday", database_path="data/x.db")
    assert s.github_organizations == ["acme", "acme-labs"]
    assert s.google_calendar_ids == ["primary", "team"]
    assert s.week_end_weekday == 6
    assert s.database_path.is_absolute()


@pytest.mark.parametrize("field, value", [
    ("app_timezone", "Not/AZone"),
    ("hours_decimal_places", 7),
])
def test_invalid_settings_rejected(field, value):
    with pytest.raises(ValueError):
        Settings(_env_file=None, **{field: value})


def test_token_never_in_repr_or_problems(settings):
    assert TOKEN not in repr(settings)
    assert TOKEN not in str(config_problems(settings))


def test_config_problems_are_actionable(tmp_path):
    s = Settings(_env_file=None, google_oauth_client_file=tmp_path / "missing.json",
                 project_mapping_file=tmp_path / "nope.json", github_token=None)
    messages = " ".join(p.message for p in config_problems(s))
    assert "GITHUB_TOKEN" in messages and "OAuth client file not found" in messages and "mapping" in messages.lower()


def test_dashboard_overrides_layer_on_env(tmp_path):
    db = init_database(tmp_path / "s.db")
    db.set_app_setting("github_organizations", ["from-dashboard"])
    s = load_settings(db, _env_file=None, github_organizations=["from-env"])
    assert s.github_organizations == ["from-env"]  # explicit overrides win
    s = load_settings(db, _env_file=None)
    assert s.github_organizations == ["from-dashboard"]


def test_secrets_cannot_be_stored_in_database(tmp_path):
    db = init_database(tmp_path / "s.db")
    for key in ("github_token", "client_secret", "payroll_password", "session_cookie"):
        with pytest.raises(ValueError):
            db.set_app_setting(key, "x")


def test_redaction():
    text = f"Authorization: Bearer {TOKEN} and github_pat_ABCDEFGHIJKLMNOPQRSTUVWX and ya29.abc-def"
    out = redact(text)
    assert TOKEN not in out and "github_pat_" not in out and "ya29.abc" not in out
    assert redact("secret=hunter2value", ["hunter2value"]) == "secret=[REDACTED]"


def test_log_filter_redacts(caplog):
    logger = logging.getLogger("redaction-test")
    handler = logging.StreamHandler()
    handler.addFilter(RedactingFilter([TOKEN]))
    logger.addHandler(handler)
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "token=%s", (TOKEN,), None)
    RedactingFilter([TOKEN]).filter(record)
    assert TOKEN not in record.getMessage()


def test_schema_has_no_secret_columns(ctx):
    columns = []
    for table in ctx.db.query("SELECT name FROM sqlite_master WHERE type='table'"):
        columns += [c["name"] for c in ctx.db.query(f"PRAGMA table_info({table['name']})")]
    assert not [c for c in columns if any(h in c.lower() for h in ("password", "cookie", "secret", "token"))]


def test_migrations_are_idempotent(tmp_path):
    db = init_database(tmp_path / "m.db")
    assert db.migrate() == []
    assert db.schema_version() == 2
    expected = {"projects", "repository_mappings", "calendar_mappings", "evidence_records", "daily_allocations",
                "project_allocations", "workday_exceptions", "collection_runs", "approval_records",
                "audit_events"}
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert expected <= tables


def test_legacy_xero_env_names_still_accepted(monkeypatch):
    monkeypatch.setenv("XERO_HOURS_FORMAT", "hhmm")
    monkeypatch.setenv("XERO_DECIMAL_PLACES", "3")
    monkeypatch.setenv("XERO_ROUNDING_STRATEGY", "per_entry")
    monkeypatch.setenv("XERO_WEEK_END_WEEKDAY", "saturday")
    s = Settings(_env_file=None)
    assert (s.hours_format, s.hours_decimal_places, s.hours_rounding_strategy, s.week_end_weekday) == (
        "hhmm", 3, "per_entry", 5)
    monkeypatch.setenv("HOURS_FORMAT", "decimal")
    assert Settings(_env_file=None).hours_format == "decimal"


def test_migration_from_v1_renames_and_drops_xero(tmp_path):
    import sqlite3

    from models.database import MIGRATIONS, Database

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    conn.executescript(MIGRATIONS[0][2])
    conn.execute("INSERT INTO schema_migrations VALUES (1, 'initial_schema', 'x')")
    conn.execute("INSERT INTO projects(xero_name, created_at, updated_at) VALUES ('Kept', 'x', 'x')")
    conn.execute("INSERT INTO projects(xero_name, active, in_mapping, discovered_in_xero, created_at, updated_at) "
                 "VALUES ('Seen only in Xero', 0, 0, 1, 'x', 'x')")
    conn.commit()
    conn.close()

    db = Database(path)
    assert db.migrate() == [2]
    assert [r["name"] for r in db.query("SELECT name FROM projects")] == ["Kept"]
    columns = {c["name"] for c in db.query("PRAGMA table_info(projects)")}
    assert not {c for c in columns if "xero" in c}
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "xero_entry_runs" not in tables
