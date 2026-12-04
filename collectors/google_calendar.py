"""Google Calendar evidence collector (OAuth 2.0, read-only scopes).

Scopes requested are the narrowest that allow listing calendars and reading
events. The OAuth token is written to ``GOOGLE_TOKEN_FILE`` with ``0600``
permissions; the file is git-ignored and never stored in the database.

Events are evidence of *scheduled* time only. Cancelled events, events
marked free, declined invitations, all-day events, and working-location /
out-of-office entries are kept in the evidence history but flagged with an
``excluded_reason`` so they are not used for working-time inference.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from collectors import CollectionIssue, ProgressCallback, noop_progress
from core.timeutils import local_day_bounds, parse_iso_datetime
from models.schemas import EvidenceIn

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.readonly",
]

EXCLUDED_EVENT_TYPES = {"workingLocation": "working_location", "outOfOffice": "out_of_office", "birthday": "birthday"}


class GoogleCalendarError(Exception):
    pass


class GoogleCalendarAuthError(GoogleCalendarError):
    pass


def _write_token(token_file: Path, payload: str) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(token_file.parent, 0o700)
    except OSError:
        pass
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.chmod(token_file, 0o600)


def load_credentials(
    client_file: Path | None, token_file: Path, *, interactive: bool = True, token_json: str | None = None
) -> Any:
    """Load, refresh, or obtain OAuth credentials.

    ``token_json`` seeds ``token_file`` when it does not exist yet, so hosted
    deployments can supply an already-authorised token through their secrets.

    ``interactive=True`` opens the system browser for consent when no valid
    token exists (a local loopback redirect is used; no secrets are typed into
    this application).
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    if token_json and token_json.strip() and not token_file.exists():
        _write_token(token_file, token_json.strip())
    creds = None
    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        except (ValueError, KeyError):
            log.warning("Stored Google token is unreadable; re-authorisation required")
            creds = None
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _write_token(token_file, creds.to_json())
            return creds
        except RefreshError:
            log.warning("Google token refresh failed; re-authorisation required")
            creds = None
    if not interactive:
        raise GoogleCalendarAuthError(
            "Google Calendar is not authorised yet. Use 'Authorise Google Calendar' first "
            "(hosted app: set GOOGLE_TOKEN_JSON in the app's secrets from a fresh local authorisation)."
        )
    if client_file is None or not client_file.is_file():
        raise GoogleCalendarAuthError(
            "GOOGLE_OAUTH_CLIENT_FILE is missing. Create a Desktop OAuth client in Google Cloud Console and download its JSON."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, authorization_prompt_message="")
    _write_token(token_file, creds.to_json())
    return creds


def revoke_local_token(token_file: Path) -> bool:
    if token_file.exists():
        token_file.unlink()
        return True
    return False


class CalendarApi(Protocol):
    def list_calendars(self) -> list[dict[str, Any]]: ...

    def list_events(
        self, calendar_id: str, time_min: str, time_max: str, time_zone: str, page_token: str | None
    ) -> dict[str, Any]: ...


class GoogleCalendarApi:
    """Adapter around ``googleapiclient`` so the collector can be tested with fakes."""

    def __init__(self, credentials: Any) -> None:
        from googleapiclient.discovery import build

        self._service = build("calendar", "v3", credentials=credentials, cache_discovery=False)

    def list_calendars(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        token = None
        while True:
            response = self._service.calendarList().list(pageToken=token, maxResults=250).execute()
            items.extend(response.get("items", []))
            token = response.get("nextPageToken")
            if not token:
                return items

    def list_events(
        self, calendar_id: str, time_min: str, time_max: str, time_zone: str, page_token: str | None
    ) -> dict[str, Any]:
        return (
            self._service.events()
            .list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                timeZone=time_zone,
                singleEvents=True,
                orderBy="startTime",
                showDeleted=True,
                maxResults=250,
                pageToken=page_token,
            )
            .execute()
        )


@dataclass
class CalendarCollectionResult:
    records: list[EvidenceIn] = field(default_factory=list)
    issues: list[CollectionIssue] = field(default_factory=list)
    calendars: dict[str, str] = field(default_factory=dict)
    complete: bool = True


def _self_response(event: dict[str, Any]) -> str | None:
    for attendee in event.get("attendees") or []:
        if attendee.get("self"):
            return attendee.get("responseStatus")
    if (event.get("organizer") or {}).get("self") or (event.get("creator") or {}).get("self"):
        return "organizer"
    if not event.get("attendees"):
        return "owner"
    return None


class GoogleCalendarCollector:
    def __init__(self, api: CalendarApi, tz: ZoneInfo) -> None:
        self.api = api
        self.tz = tz

    def list_calendars(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c["id"],
                "summary": c.get("summaryOverride") or c.get("summary") or c["id"],
                "primary": bool(c.get("primary")),
                "access_role": c.get("accessRole"),
            }
            for c in self.api.list_calendars()
        ]

    def _iter_events(self, calendar_id: str, time_min: str, time_max: str) -> Iterator[dict[str, Any]]:
        token: str | None = None
        while True:
            response = self.api.list_events(calendar_id, time_min, time_max, str(self.tz.key), token)
            yield from response.get("items", [])
            token = response.get("nextPageToken")
            if not token:
                return

    def collect(
        self, calendar_ids: list[str], start: date, end: date, progress: ProgressCallback = noop_progress
    ) -> CalendarCollectionResult:
        if end < start:
            raise ValueError("end date is before start date")
        result = CalendarCollectionResult()
        try:
            calendars = self.list_calendars()
            names = {c["id"]: c["summary"] for c in calendars}
            primary = next((c for c in calendars if c["primary"]), None)
            if primary:
                names["primary"] = primary["summary"]
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            names = {}
            result.issues.append(CollectionIssue("calendars", f"Could not list calendars: {exc}"))
        start_dt, _ = local_day_bounds(start, self.tz)
        _, end_dt = local_day_bounds(end, self.tz)
        for index, calendar_id in enumerate(calendar_ids):
            name = names.get(calendar_id, calendar_id)
            result.calendars[calendar_id] = name
            progress(f"Reading calendar '{name}'", index / max(len(calendar_ids), 1))
            try:
                for event in self._iter_events(calendar_id, start_dt.isoformat(), end_dt.isoformat()):
                    record = self.event_to_evidence(event, calendar_id, name)
                    if record is not None:
                        result.records.append(record)
            except Exception as exc:  # noqa: BLE001 - HttpError and network errors
                result.complete = False
                result.issues.append(CollectionIssue(name, _describe_google_error(exc), "error"))
        progress("Calendar collection finished", 1.0)
        return result

    def event_to_evidence(self, event: dict[str, Any], calendar_id: str, calendar_name: str) -> EvidenceIn | None:
        start = event.get("start") or {}
        end = event.get("end") or {}
        event_id = event.get("id")
        if not event_id or not (start.get("dateTime") or start.get("date")):
            return None  # deleted instances without times cannot be dated
        all_day = "dateTime" not in start
        if all_day:
            start_day = date.fromisoformat(start["date"])
            end_day = date.fromisoformat(end.get("date", start["date"]))
            occurred_at = local_day_bounds(start_day, self.tz)[0]
            ended_at = local_day_bounds(end_day, self.tz)[0] if end_day > start_day else local_day_bounds(start_day, self.tz)[1]
        else:
            occurred_at = parse_iso_datetime(start["dateTime"])
            ended_at = parse_iso_datetime(end["dateTime"]) if end.get("dateTime") else occurred_at
        status = event.get("status", "confirmed")
        transparency = event.get("transparency", "opaque")
        response = _self_response(event)
        event_type = event.get("eventType", "default")
        excluded = None
        if status == "cancelled":
            excluded = "cancelled"
        elif transparency == "transparent":
            excluded = "marked_free"
        elif response == "declined":
            excluded = "declined"
        elif event_type in EXCLUDED_EVENT_TYPES:
            excluded = EXCLUDED_EVENT_TYPES[event_type]
        elif all_day:
            excluded = "all_day_event"
        local_start = occurred_at.astimezone(self.tz)
        ical = event.get("iCalUID") or event_id
        return EvidenceIn(
            source_type="calendar_event",
            source_id=f"{calendar_id}:{event_id}",
            dedupe_key=f"calendar_event:{ical}:{occurred_at.astimezone(ZoneInfo('UTC')).isoformat()}",
            calendar_id=calendar_id,
            calendar_name=calendar_name,
            occurred_at=occurred_at,
            ended_at=ended_at,
            activity_date=local_start.date(),
            all_day=all_day,
            title=(event.get("summary") or "(no title)").strip(),
            description=(event.get("description") or None),
            url=event.get("htmlLink"),
            response_status=response,
            event_status=status,
            transparency=transparency,
            excluded_reason=excluded,
            metadata={
                "event_type": event_type,
                "attendee_count": len(event.get("attendees") or []),
                "recurring_event_id": event.get("recurringEventId"),
                "location": (event.get("location") or "")[:200] or None,
            },
        )


def _describe_google_error(exc: Exception) -> str:
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status == 401:
        return "Google rejected the credentials (401). Re-authorise Google Calendar."
    if status == 403:
        return "Access denied (403). Check the calendar is shared with you and the Calendar API is enabled."
    if status == 404:
        return "Calendar not found (404). Check the calendar ID."
    if status == 429:
        return "Google API quota exceeded (429). Wait and retry."
    return f"Calendar API error: {exc}"
