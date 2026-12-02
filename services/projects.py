"""Synchronise the project mapping file with the database."""

from __future__ import annotations

from typing import Any

from core.mapping import ProjectMappingConfig
from core.timeutils import utcnow_iso
from models.database import Database, dumps


def sync_projects(db: Database, config: ProjectMappingConfig) -> dict[str, int]:
    """Upsert mapped projects; projects no longer in the file become inactive.

    Rows are never deleted so historical allocations stay referentially valid.
    """
    now = utcnow_iso()
    ids: dict[str, int] = {}
    with db.connect() as conn:
        conn.execute("UPDATE projects SET in_mapping = 0, active = 0, updated_at = ?", (now,))
        for entry in config.projects:
            conn.execute(
                "INSERT INTO projects(xero_name, aliases_json, active, in_mapping, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT(xero_name) DO UPDATE SET "
                "aliases_json = excluded.aliases_json, active = excluded.active, in_mapping = 1, updated_at = excluded.updated_at",
                (entry.xero_name, dumps(entry.aliases), int(entry.active), now, now),
            )
            pid = conn.execute("SELECT id FROM projects WHERE xero_name = ?", (entry.xero_name,)).fetchone()["id"]
            ids[entry.xero_name] = pid
            conn.execute("DELETE FROM repository_mappings WHERE project_id = ?", (pid,))
            conn.execute("DELETE FROM calendar_mappings WHERE project_id = ?", (pid,))
            for pattern in entry.github_repositories:
                conn.execute(
                    "INSERT INTO repository_mappings(project_id, pattern, created_at) VALUES (?, ?, ?)", (pid, pattern, now)
                )
            for kw in entry.calendar_keywords:
                conn.execute(
                    "INSERT INTO calendar_mappings(project_id, keyword, kind, created_at) VALUES (?, ?, 'keyword', ?)",
                    (pid, kw, now),
                )
            for alias in entry.aliases:
                conn.execute(
                    "INSERT OR IGNORE INTO calendar_mappings(project_id, keyword, kind, created_at) VALUES (?, ?, 'alias', ?)",
                    (pid, alias, now),
                )
        db.audit(conn, "projects", None, "synced_from_mapping", {"projects": sorted(ids)})
    return ids


def list_projects(db: Database, *, active_only: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM projects"
    if active_only:
        sql += " WHERE active = 1"
    return db.query(sql + " ORDER BY xero_name")


def project_id_map(db: Database, *, active_only: bool = False) -> dict[str, int]:
    return {row["xero_name"]: row["id"] for row in list_projects(db, active_only=active_only)}


def record_xero_tracking_options(db: Database, names: list[str]) -> None:
    """Remember tracking-category names actually displayed by Xero."""
    now = utcnow_iso()
    with db.connect() as conn:
        for name in names:
            name = name.strip()
            if not name:
                continue
            conn.execute(
                "INSERT INTO projects(xero_name, active, in_mapping, discovered_in_xero, last_seen_in_xero_at, created_at, updated_at) "
                "VALUES (?, 0, 0, 1, ?, ?, ?) ON CONFLICT(xero_name) DO UPDATE SET discovered_in_xero = 1, "
                "last_seen_in_xero_at = excluded.last_seen_in_xero_at, updated_at = excluded.updated_at",
                (name, now, now, now),
            )
        db.audit(conn, "projects", None, "xero_tracking_options_discovered", {"names": names})


def discovered_xero_names(db: Database) -> set[str] | None:
    """Names seen in Xero, or None when no discovery has been recorded yet."""
    rows = db.query("SELECT xero_name FROM projects WHERE discovered_in_xero = 1")
    return {row["xero_name"] for row in rows} if rows else None
