"""Run collectors, record collection runs, and ingest evidence."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from collectors import CollectionIssue, ProgressCallback, noop_progress
from collectors.github import GitHubClient, GitHubCollector, GitHubError
from collectors.google_calendar import (
    GoogleCalendarApi,
    GoogleCalendarCollector,
    GoogleCalendarError,
    load_credentials,
)
from core.redaction import redact
from core.timeutils import utcnow_iso
from models.database import dumps
from services.context import AppContext
from services.evidence import IngestResult


@dataclass
class CollectionOutcome:
    run_id: int
    status: str
    ingest: IngestResult = field(default_factory=IngestResult)
    issues: list[CollectionIssue] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def _start_run(ctx: AppContext, source: str, start: date, end: date, params: dict[str, Any]) -> int:
    with ctx.db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO collection_runs(source, status, period_start, period_end, params_json, started_at) "
            "VALUES (?, 'running', ?, ?, ?, ?)",
            (source, start.isoformat(), end.isoformat(), dumps(params), utcnow_iso()),
        )
        run_id = int(cur.lastrowid)
        ctx.db.audit(conn, "collection_runs", run_id, "started", {"source": source, **params})
    return run_id


def _finish_run(ctx: AppContext, outcome: CollectionOutcome) -> None:
    secrets = ctx.settings.secret_values()
    errors = [{"scope": i.scope, "severity": i.severity, "message": redact(i.message, secrets)} for i in outcome.issues]
    with ctx.db.connect() as conn:
        conn.execute(
            "UPDATE collection_runs SET status = ?, records_seen = ?, records_new = ?, records_updated = ?, errors_json = ?, "
            "finished_at = ? WHERE id = ?",
            (outcome.status, outcome.ingest.seen, outcome.ingest.new, outcome.ingest.updated, dumps(errors),
             utcnow_iso(), outcome.run_id),
        )
        ctx.db.audit(conn, "collection_runs", outcome.run_id, "finished",
                     {"status": outcome.status, "new": outcome.ingest.new, "updated": outcome.ingest.updated})


def run_github_collection(
    ctx: AppContext, start: date, end: date, progress: ProgressCallback = noop_progress, client: GitHubClient | None = None
) -> CollectionOutcome:
    s = ctx.settings
    run_id = _start_run(ctx, "github", start, end, {"organizations": s.github_organizations})
    outcome = CollectionOutcome(run_id=run_id, status="failed")
    try:
        if client is None:
            if not s.has_github_token:
                raise GitHubError("GITHUB_TOKEN is not set in .env")
            client = GitHubClient(
                s.github_token.get_secret_value(),  # type: ignore[union-attr]
                api_url=s.github_api_url,
                timeout=s.github_request_timeout_seconds,
                max_rate_limit_wait=s.github_max_rate_limit_wait_seconds,
            )
        if not s.github_organizations:
            raise GitHubError("No GitHub organizations configured")
        collector = GitHubCollector(
            client, s.github_organizations, ctx.tz, expected_username=s.github_username, include_issues=s.github_include_issues
        )
        result = collector.collect(start, end, progress)
        outcome.issues = result.issues
        outcome.details = {"login": result.login, "repositories": len(result.repositories)}
        outcome.ingest = ctx.evidence.ingest(result.records, run_id)
        outcome.status = "succeeded" if result.complete and not any(i.severity == "error" for i in result.issues) else "partial"
    except GitHubError as exc:
        outcome.issues.append(CollectionIssue("github", redact(str(exc), s.secret_values()), "error"))
    finally:
        _finish_run(ctx, outcome)
    return outcome


def calendar_collector(ctx: AppContext, *, interactive: bool = False) -> GoogleCalendarCollector:
    s = ctx.settings
    creds = load_credentials(
        s.google_oauth_client_file,
        s.google_token_file,
        interactive=interactive and not s.cloud_deployment,
        token_json=s.google_token_json.get_secret_value() if s.has_google_token_json else None,  # type: ignore[union-attr]
    )
    return GoogleCalendarCollector(GoogleCalendarApi(creds), ctx.tz)


def run_calendar_collection(
    ctx: AppContext,
    start: date,
    end: date,
    progress: ProgressCallback = noop_progress,
    collector: GoogleCalendarCollector | None = None,
) -> CollectionOutcome:
    calendars = ctx.settings.google_calendar_ids
    run_id = _start_run(ctx, "google_calendar", start, end, {"calendars": calendars})
    outcome = CollectionOutcome(run_id=run_id, status="failed")
    try:
        collector = collector or calendar_collector(ctx)
        result = collector.collect(calendars, start, end, progress)
        outcome.issues = result.issues
        outcome.details = {"calendars": result.calendars}
        outcome.ingest = ctx.evidence.ingest(result.records, run_id)
        outcome.status = "succeeded" if result.complete and not result.issues else "partial"
    except GoogleCalendarError as exc:
        outcome.issues.append(CollectionIssue("google_calendar", str(exc), "error"))
    except Exception as exc:  # noqa: BLE001 - surface unexpected API/network errors
        outcome.issues.append(CollectionIssue("google_calendar", f"Unexpected error: {exc}", "error"))
    finally:
        _finish_run(ctx, outcome)
    return outcome


def recent_runs(ctx: AppContext, limit: int = 20) -> list[dict[str, Any]]:
    return ctx.db.query("SELECT * FROM collection_runs ORDER BY id DESC LIMIT ?", (limit,))
