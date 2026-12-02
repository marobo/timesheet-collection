"""Audit records of every Xero browser action (inspect/preview/fill/verify/save)."""

from __future__ import annotations

from datetime import date
from typing import Any

from core.timeutils import utcnow_iso
from models.database import Database, dumps


def record_xero_run(
    db: Database,
    action: str,
    status: str,
    *,
    week_ending: date | None = None,
    plan: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    confirmed: list[str] | None = None,
    message: str | None = None,
) -> int:
    now = utcnow_iso()
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO xero_entry_runs(action, status, week_ending, plan_hash, plan_json, result_json, "
            "confirmed_overwrites_json, message, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                action,
                status,
                week_ending.isoformat() if week_ending else None,
                (plan or {}).get("plan_hash"),
                dumps(plan or {}),
                dumps(result or {}),
                dumps(sorted(confirmed or [])),
                message,
                now,
                now,
            ),
        )
        run_id = int(cur.lastrowid)
        db.audit(conn, "xero_entry_runs", run_id, action, {"status": status, "message": message})
    return run_id


def recent_xero_runs(db: Database, limit: int = 30) -> list[dict[str, Any]]:
    return db.query(
        "SELECT id, action, status, week_ending, plan_hash, message, started_at FROM xero_entry_runs ORDER BY id DESC LIMIT ?",
        (limit,),
    )
