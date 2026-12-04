"""SQLite storage with versioned migrations and an audit trail.

Tables never hold passwords, session cookies, or OAuth secrets. Evidence
records keep only the fields needed for review (no raw API payloads).
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.timeutils import utcnow_iso

MIGRATIONS: list[tuple[int, str, str]] = [
    (
        1,
        "initial_schema",
        """
        CREATE TABLE app_settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE projects (
            id INTEGER PRIMARY KEY,
            xero_name TEXT NOT NULL UNIQUE,
            aliases_json TEXT NOT NULL DEFAULT '[]',
            active INTEGER NOT NULL DEFAULT 1,
            in_mapping INTEGER NOT NULL DEFAULT 1,
            discovered_in_xero INTEGER NOT NULL DEFAULT 0,
            last_seen_in_xero_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE repository_mappings (
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            pattern TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (project_id, pattern)
        );

        CREATE TABLE calendar_mappings (
            id INTEGER PRIMARY KEY,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            keyword TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('keyword', 'alias')),
            created_at TEXT NOT NULL,
            UNIQUE (project_id, keyword, kind)
        );

        CREATE TABLE collection_runs (
            id INTEGER PRIMARY KEY,
            source TEXT NOT NULL CHECK (source IN ('github', 'google_calendar')),
            status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'partial', 'failed')),
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            params_json TEXT NOT NULL DEFAULT '{}',
            records_seen INTEGER NOT NULL DEFAULT 0,
            records_new INTEGER NOT NULL DEFAULT 0,
            records_updated INTEGER NOT NULL DEFAULT 0,
            errors_json TEXT NOT NULL DEFAULT '[]',
            started_at TEXT NOT NULL,
            finished_at TEXT
        );

        CREATE TABLE evidence_records (
            id INTEGER PRIMARY KEY,
            source_type TEXT NOT NULL,
            source_id TEXT NOT NULL,
            dedupe_key TEXT NOT NULL,
            duplicate_of INTEGER REFERENCES evidence_records(id),
            organization TEXT,
            repository TEXT,
            calendar_id TEXT,
            calendar_name TEXT,
            activity_date TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            ended_at TEXT,
            all_day INTEGER NOT NULL DEFAULT 0,
            duration_minutes INTEGER,
            title TEXT NOT NULL,
            description TEXT,
            url TEXT,
            response_status TEXT,
            event_status TEXT,
            transparency TEXT,
            excluded_reason TEXT,
            project_id INTEGER REFERENCES projects(id),
            classification TEXT NOT NULL CHECK (classification IN ('mapped', 'unmapped', 'ambiguous', 'manual')),
            classification_reason TEXT,
            confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
            review_status TEXT NOT NULL DEFAULT 'pending' CHECK (review_status IN ('pending', 'accepted', 'rejected')),
            metadata_json TEXT NOT NULL DEFAULT '{}',
            first_collection_run_id INTEGER REFERENCES collection_runs(id),
            last_collection_run_id INTEGER REFERENCES collection_runs(id),
            collected_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (source_type, source_id)
        );
        CREATE INDEX ix_evidence_activity_date ON evidence_records(activity_date);
        CREATE INDEX ix_evidence_dedupe ON evidence_records(dedupe_key);

        CREATE TABLE workday_exceptions (
            id INTEGER PRIMARY KEY,
            work_date TEXT NOT NULL UNIQUE,
            exception_type TEXT NOT NULL CHECK (exception_type IN (
                'annual_leave', 'sick_leave', 'public_holiday', 'reduced_day',
                'travel', 'fieldwork', 'weekend_work', 'other')),
            expected_minutes INTEGER NOT NULL CHECK (expected_minutes >= 0),
            description TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE daily_allocations (
            id INTEGER PRIMARY KEY,
            work_date TEXT NOT NULL UNIQUE,
            day_type TEXT NOT NULL CHECK (day_type IN ('workday', 'weekend', 'exception')),
            expected_minutes INTEGER NOT NULL CHECK (expected_minutes >= 0),
            status TEXT NOT NULL CHECK (status IN ('needs_review', 'edited', 'approved')),
            proposal_notes_json TEXT NOT NULL DEFAULT '[]',
            contested_minutes INTEGER NOT NULL DEFAULT 0,
            approval_hash TEXT,
            approved_at TEXT,
            proposed_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE project_allocations (
            id INTEGER PRIMARY KEY,
            daily_allocation_id INTEGER NOT NULL REFERENCES daily_allocations(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            proposed_minutes INTEGER CHECK (proposed_minutes IS NULL OR proposed_minutes >= 0),
            confirmed_minutes INTEGER CHECK (confirmed_minutes IS NULL OR confirmed_minutes >= 0),
            origin TEXT NOT NULL CHECK (origin IN ('evidence', 'manual')),
            confidence TEXT CHECK (confidence IS NULL OR confidence IN ('high', 'medium', 'low')),
            basis TEXT,
            evidence_ids_json TEXT NOT NULL DEFAULT '[]',
            evidence_summary TEXT,
            note TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (daily_allocation_id, project_id)
        );

        CREATE TABLE approval_records (
            id INTEGER PRIMARY KEY,
            daily_allocation_id INTEGER NOT NULL REFERENCES daily_allocations(id),
            work_date TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('approved', 'revoked')),
            approval_hash TEXT,
            snapshot_json TEXT NOT NULL,
            validation_json TEXT NOT NULL DEFAULT '[]',
            reason TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE xero_entry_runs (
            id INTEGER PRIMARY KEY,
            action TEXT NOT NULL CHECK (action IN ('inspect', 'preview', 'fill', 'verify', 'save_draft')),
            status TEXT NOT NULL CHECK (status IN ('succeeded', 'failed', 'blocked')),
            week_ending TEXT,
            plan_hash TEXT,
            plan_json TEXT NOT NULL DEFAULT '{}',
            result_json TEXT NOT NULL DEFAULT '{}',
            confirmed_overwrites_json TEXT NOT NULL DEFAULT '[]',
            message TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT
        );

        CREATE TABLE audit_events (
            id INTEGER PRIMARY KEY,
            entity TEXT NOT NULL,
            entity_id TEXT,
            action TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX ix_audit_entity ON audit_events(entity, entity_id);
        """,
    ),
    (
        2,
        "remove_xero",
        """
        ALTER TABLE projects RENAME COLUMN xero_name TO name;
        DELETE FROM projects
            WHERE discovered_in_xero = 1 AND in_mapping = 0
              AND id NOT IN (SELECT project_id FROM project_allocations)
              AND id NOT IN (SELECT project_id FROM evidence_records WHERE project_id IS NOT NULL)
              AND id NOT IN (SELECT project_id FROM repository_mappings)
              AND id NOT IN (SELECT project_id FROM calendar_mappings);
        ALTER TABLE projects DROP COLUMN discovered_in_xero;
        ALTER TABLE projects DROP COLUMN last_seen_in_xero_at;
        DROP TABLE xero_entry_runs;
        """,
    ),
]


def _json(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, ensure_ascii=False)


class Database:
    """Thin wrapper around sqlite3 that opens a connection per unit of work."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path) if str(path) != ":memory:" else path
        self._memory_conn: sqlite3.Connection | None = None
        if self.path == ":memory:":
            self._memory_conn = self._open(":memory:")

    @staticmethod
    def _open(target: Path | str) -> sqlite3.Connection:
        conn = sqlite3.connect(str(target), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            conn = self._memory_conn
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return
        assert isinstance(self.path, Path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._open(self.path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # -- migrations ---------------------------------------------------------
    def migrate(self) -> list[int]:
        """Apply pending migrations. Returns the versions applied."""
        applied: list[int] = []
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            done = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
            for version, name, sql in MIGRATIONS:
                if version in done:
                    continue
                conn.executescript("BEGIN;\n" + sql + "\nCOMMIT;")
                conn.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, utcnow_iso()),
                )
                applied.append(version)
        return applied

    # -- backup / restore ---------------------------------------------------
    def backup_bytes(self) -> bytes:
        """A consistent single-file copy of the database (WAL contents included)."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "backup.db"
            dest = sqlite3.connect(str(target))
            try:
                with self.connect() as conn:
                    conn.backup(dest)
            finally:
                dest.close()
            return target.read_bytes()

    def restore_bytes(self, data: bytes) -> None:
        """Replace all data with a backup made by :meth:`backup_bytes`, then migrate it.

        Raises ``ValueError`` if ``data`` is not a database from this application.
        """
        if not data.startswith(b"SQLite format 3\x00"):
            raise ValueError("Not a SQLite database file.")
        with tempfile.TemporaryDirectory() as tmp:
            source_path = Path(tmp) / "restore.db"
            source_path.write_bytes(data)
            source = sqlite3.connect(str(source_path))
            try:
                tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
                if not {"schema_migrations", "evidence_records", "projects"} <= tables:
                    raise ValueError("This file is not a Timesheet Assistant database backup.")
                version = source.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] or 0
                if version > MIGRATIONS[-1][0]:
                    raise ValueError("This backup comes from a newer version of the application.")
                with self.connect() as conn:
                    source.backup(conn)
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"Could not read the backup: {exc}") from exc
            finally:
                source.close()
        self.migrate()
        self.record_audit("database", None, "restored", {"schema_version": version})

    def schema_version(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"] or 0)

    # -- generic helpers ----------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self.connect() as conn:
            cur = conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    @staticmethod
    def audit(conn: sqlite3.Connection, entity: str, entity_id: Any, action: str, details: dict[str, Any] | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_events(entity, entity_id, action, details_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (entity, None if entity_id is None else str(entity_id), action, _json(details or {}), utcnow_iso()),
        )

    def record_audit(self, entity: str, entity_id: Any, action: str, details: dict[str, Any] | None = None) -> None:
        with self.connect() as conn:
            self.audit(conn, entity, entity_id, action, details)

    def audit_log(self, entity: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        if entity:
            return self.query(
                "SELECT * FROM audit_events WHERE entity = ? ORDER BY id DESC LIMIT ?", (entity, limit)
            )
        return self.query("SELECT * FROM audit_events ORDER BY id DESC LIMIT ?", (limit,))

    # -- app settings (non-secret preferences) ------------------------------
    _SECRET_KEY_HINTS = ("token", "secret", "password", "cookie")

    def get_app_settings(self) -> dict[str, Any]:
        rows = self.query("SELECT key, value_json FROM app_settings")
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    def set_app_setting(self, key: str, value: Any) -> None:
        if any(hint in key.lower() for hint in self._SECRET_KEY_HINTS):
            raise ValueError("Secrets must be configured in .env, not stored in the database")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                (key, _json(value), utcnow_iso()),
            )
            self.audit(conn, "app_settings", key, "updated", {"value": value})


def init_database(path: Path | str) -> Database:
    db = Database(path)
    db.migrate()
    return db


def dumps(value: Any) -> str:
    return _json(value)
