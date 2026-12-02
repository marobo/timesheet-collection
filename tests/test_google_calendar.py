from __future__ import annotations

from datetime import date
from typing import Any

from collectors.google_calendar import SCOPES, GoogleCalendarCollector
from core.timeutils import get_zone
from services.collection import run_calendar_collection

DILI = get_zone("Asia/Dili")


class FakeCalendarApi:
    def __init__(self, events: dict[str, list[list[dict[str, Any]]]], fail: set[str] | None = None) -> None:
        self.events = events
        self.fail = fail or set()
        self.calls: list[tuple[str, str | None]] = []

    def list_calendars(self):
        return [{"id": "me@example.com", "summary": "Me", "primary": True}, {"id": "team", "summary": "Team"}]

    def list_events(self, calendar_id, time_min, time_max, time_zone, page_token):
        self.calls.append((calendar_id, page_token))
        if calendar_id in self.fail:
            raise RuntimeError("HTTP 403")
        pages = self.events.get(calendar_id, [[]])
        index = int(page_token or 0)
        response = {"items": pages[index]}
        if index + 1 < len(pages):
            response["nextPageToken"] = str(index + 1)
        return response


def ev(eid, summary, start, end, **extra):
    return {"id": eid, "iCalUID": f"{eid}@google.com", "summary": summary, "status": "confirmed",
            "start": {"dateTime": start}, "end": {"dateTime": end}, "htmlLink": f"https://calendar/{eid}", **extra}


def test_minimum_read_only_scopes():
    assert all(scope.endswith(".readonly") for scope in SCOPES)


def test_event_conversion_and_exclusions():
    collector = GoogleCalendarCollector(FakeCalendarApi({}), DILI)
    timed = collector.event_to_evidence(
        ev("1", "PAS MIS workshop", "2026-03-02T09:00:00+09:00", "2026-03-02T10:30:00+09:00",
           attendees=[{"self": True, "responseStatus": "accepted"}, {"email": "x"}]),
        "primary", "Me")
    assert timed.duration_minutes == 90
    assert timed.activity_date == date(2026, 3, 2)
    assert timed.response_status == "accepted"
    assert timed.excluded_reason is None
    assert "x" not in str(timed.metadata)  # attendee emails are not stored

    utc_event = collector.event_to_evidence(ev("2", "Call", "2026-03-01T23:30:00Z", "2026-03-02T00:30:00Z"), "primary", "Me")
    assert utc_event.activity_date == date(2026, 3, 2)  # 08:30 in Dili

    assert collector.event_to_evidence({**ev("3", "x", "2026-03-02T09:00:00+09:00", "2026-03-02T10:00:00+09:00"),
                                        "status": "cancelled"}, "p", "Me").excluded_reason == "cancelled"
    assert collector.event_to_evidence({**ev("4", "x", "2026-03-02T09:00:00+09:00", "2026-03-02T10:00:00+09:00"),
                                        "transparency": "transparent"}, "p", "Me").excluded_reason == "marked_free"
    declined = ev("5", "x", "2026-03-02T09:00:00+09:00", "2026-03-02T10:00:00+09:00",
                  attendees=[{"self": True, "responseStatus": "declined"}])
    assert collector.event_to_evidence(declined, "p", "Me").excluded_reason == "declined"
    all_day = {"id": "6", "summary": "Public holiday", "start": {"date": "2026-03-03"}, "end": {"date": "2026-03-04"}}
    record = collector.event_to_evidence(all_day, "p", "Me")
    assert record.all_day and record.excluded_reason == "all_day_event" and record.duration_minutes is None
    assert collector.event_to_evidence({"id": "7", "status": "cancelled"}, "p", "Me") is None


def test_pagination_and_errors_per_calendar():
    api = FakeCalendarApi(
        {"me@example.com": [[ev("1", "a", "2026-03-02T09:00:00+09:00", "2026-03-02T10:00:00+09:00")],
                            [ev("2", "b", "2026-03-03T09:00:00+09:00", "2026-03-03T10:00:00+09:00")]]},
        fail={"team"},
    )
    result = GoogleCalendarCollector(api, DILI).collect(["me@example.com", "team"], date(2026, 3, 1), date(2026, 3, 31))
    assert [r.source_id for r in result.records] == ["me@example.com:1", "me@example.com:2"]
    assert not result.complete and result.issues[0].scope == "Team"
    assert result.calendars == {"me@example.com": "Me", "team": "Team"}


def test_calendar_run_dedupes_across_calendars(ctx):
    shared = ev("m1", "ACHIEVE steering", "2026-03-02T09:00:00+09:00", "2026-03-02T10:00:00+09:00")
    api = FakeCalendarApi({"me@example.com": [[shared]], "team": [[shared]]})
    ctx.settings = ctx.settings.model_copy(update={"google_calendar_ids": ["me@example.com", "team"]})
    outcome = run_calendar_collection(ctx, date(2026, 3, 1), date(2026, 3, 31),
                                      collector=GoogleCalendarCollector(api, DILI))
    assert outcome.ingest.new == 2
    rows = ctx.db.query("SELECT * FROM evidence_records ORDER BY id")
    assert rows[1]["duplicate_of"] == rows[0]["id"]
    assert rows[0]["project_id"] is not None and rows[0]["confidence"] == "medium"
    again = run_calendar_collection(ctx, date(2026, 3, 1), date(2026, 3, 31), collector=GoogleCalendarCollector(api, DILI))
    assert again.ingest.new == 0


def test_missing_oauth_client_is_actionable(ctx):
    outcome = run_calendar_collection(ctx, date(2026, 3, 1), date(2026, 3, 31))
    assert outcome.status == "failed"
    assert "not authorised" in outcome.issues[0].message or "GOOGLE_OAUTH_CLIENT_FILE" in outcome.issues[0].message
