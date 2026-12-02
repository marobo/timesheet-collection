from __future__ import annotations

import time
from datetime import date

import pytest
import responses

from collectors.github import (
    GitHubAuthError,
    GitHubClient,
    GitHubCollector,
    GitHubRateLimitError,
)
from core.timeutils import get_zone
from services.collection import run_github_collection

API = "https://api.github.com"
TOKEN = "ghp_testtoken0123456789abcdefghijkl"
DILI = get_zone("Asia/Dili")


def client(**kw):
    return GitHubClient(TOKEN, sleep=lambda s: None, **kw)


def _register_happy_path(rsps: responses.RequestsMock) -> None:
    rsps.get(f"{API}/user", json={"login": "dev1", "id": 1})
    rsps.get(
        f"{API}/orgs/acme/repos",
        json=[
            {"full_name": "acme/pas-mis", "owner": {"login": "acme"}, "pushed_at": "2026-03-05T00:00:00Z"},
            {"full_name": "acme/stale", "owner": {"login": "acme"}, "pushed_at": "2025-01-01T00:00:00Z"},
        ],
        headers={"Link": f'<{API}/orgs/acme/repos?page=2>; rel="next"'},
        match=[responses.matchers.query_param_matcher({"per_page": "100", "type": "all", "sort": "pushed"})],
    )
    rsps.get(
        f"{API}/orgs/acme/repos",
        json=[
            {"full_name": "acme/secret", "owner": {"login": "acme"}, "pushed_at": "2026-03-05T00:00:00Z"},
            {"full_name": "other/fork", "owner": {"login": "other"}, "pushed_at": "2026-03-05T00:00:00Z"},
        ],
        match=[responses.matchers.query_param_matcher({"page": "2"})],
    )
    rsps.get(
        f"{API}/repos/acme/pas-mis/commits",
        json=[
            # 2026-03-01T16:00Z is 2 March 01:00 in Dili -> inside March
            {"sha": "aaa", "html_url": "https://github.com/acme/pas-mis/commit/aaa", "author": {"login": "dev1"},
             "commit": {"message": "Add MIS report\n\nDetails", "author": {"date": "2026-03-01T16:00:00Z"}}},
            # 2026-02-28T14:00Z is 28 Feb 23:00 in Dili -> outside March
            {"sha": "bbb", "html_url": "x", "author": {"login": "dev1"},
             "commit": {"message": "Old", "author": {"date": "2026-02-28T14:00:00Z"}}},
        ],
    )
    rsps.get(f"{API}/repos/acme/secret/commits", status=404, json={"message": "Not Found"})
    rsps.add_callback(responses.GET, f"{API}/search/issues", callback=_search)


PR7 = {
    "number": 7, "title": "MIS export", "repository_url": f"{API}/repos/acme/pas-mis",
    "html_url": "https://github.com/acme/pas-mis/pull/7", "created_at": "2026-03-03T01:00:00Z",
    "closed_at": "2026-03-04T01:00:00Z", "state": "closed", "pull_request": {"merged_at": "2026-03-04T01:00:00Z"},
}
SEARCHES: list[str] = []


def _search(request):
    import json
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(request.url).query)["q"][0]
    SEARCHES.append(q)
    items = [PR7] if q.startswith("is:pr") else []
    return 200, {}, json.dumps({"total_count": len(items), "items": items})


@responses.activate
def test_collects_commits_prs_reviews_with_timezone_and_pagination():
    rsps = responses.mock
    _register_happy_path(rsps)
    rsps.get(f"{API}/repos/acme/pas-mis/pulls/7/reviews", json=[
        {"id": 99, "user": {"login": "dev1"}, "state": "APPROVED", "submitted_at": "2026-03-05T02:00:00Z", "html_url": "r"},
        {"id": 100, "user": {"login": "someone"}, "state": "APPROVED", "submitted_at": "2026-03-05T02:00:00Z"},
        {"id": 101, "user": {"login": "dev1"}, "state": "PENDING", "submitted_at": None},
    ])
    collector = GitHubCollector(client(), ["acme"], DILI, include_issues=False)
    result = collector.collect(date(2026, 3, 1), date(2026, 3, 31))

    commits = [r for r in result.records if r.source_type == "github_commit"]
    assert [c.source_id for c in commits] == ["acme/pas-mis@aaa"]
    assert commits[0].activity_date == date(2026, 3, 2)
    assert "acme/secret" in result.repositories and "other/fork" not in result.repositories
    assert any("acme/secret" in i.scope for i in result.issues)  # inaccessible repo reported, not fatal
    reviews = [r for r in result.records if r.source_type == "github_review"]
    assert [r.source_id for r in reviews] == ["acme/pas-mis#7:review:99"]
    prs = {r.source_id for r in result.records if r.source_type == "github_pull_request"}
    assert prs == {"acme/pas-mis#7:opened", "acme/pas-mis#7:merged"}
    # Queries filter by the authenticated login and use Dili-offset timestamps.
    assert any(q.startswith("is:pr org:acme author:dev1 updated:2026-03-01T00:00:00+09:00..") for q in SEARCHES)
    assert any("reviewed-by:dev1" in q for q in SEARCHES)


@responses.activate
def test_stale_repos_are_skipped_without_requests():
    rsps = responses.mock
    rsps.get(f"{API}/user", json={"login": "dev1"})
    rsps.get(f"{API}/orgs/acme/repos", json=[
        {"full_name": "acme/stale", "owner": {"login": "acme"}, "pushed_at": "2025-01-01T00:00:00Z"}])
    rsps.get(f"{API}/search/issues", json={"total_count": 0, "items": []})
    GitHubCollector(client(), ["acme"], DILI, include_issues=False).collect(date(2026, 3, 1), date(2026, 3, 31))
    assert not any("/commits" in c.request.url for c in rsps.calls)


@responses.activate
def test_rate_limit_short_wait_is_retried():
    slept: list[float] = []
    reset = int(time.time()) + 5
    responses.get(f"{API}/user", status=403, json={"message": "rate limit"},
                  headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})
    responses.get(f"{API}/user", json={"login": "dev1"})
    c = GitHubClient(TOKEN, sleep=slept.append, max_rate_limit_wait=60)
    assert c.authenticated_user()["login"] == "dev1"
    assert slept and slept[0] <= 7


@responses.activate
def test_rate_limit_long_wait_raises():
    responses.get(f"{API}/user", status=429, json={"message": "slow down"}, headers={"Retry-After": "3600"})
    with pytest.raises(GitHubRateLimitError):
        client(max_rate_limit_wait=10).authenticated_user()


@responses.activate
def test_bad_token_and_no_token_leak():
    responses.get(f"{API}/user", status=401, json={"message": "Bad credentials"})
    with pytest.raises(GitHubAuthError) as exc:
        client().authenticated_user()
    assert TOKEN not in str(exc.value)


@responses.activate
def test_network_errors_are_retried_then_reported():
    import requests

    responses.get(f"{API}/user", body=requests.ConnectionError("boom"))
    with pytest.raises(Exception) as exc:
        client(max_retries=2).authenticated_user()
    assert "Network error" in str(exc.value)


@responses.activate
def test_run_records_collection_and_is_idempotent(ctx):
    rsps = responses.mock
    _register_happy_path(rsps)
    rsps.get(f"{API}/repos/acme/pas-mis/pulls/7/reviews", json=[])
    rsps.get(f"{API}/repos/acme/pas-mis/issues/7/comments", json=[])
    first = run_github_collection(ctx, date(2026, 3, 1), date(2026, 3, 31), client=client())
    second = run_github_collection(ctx, date(2026, 3, 1), date(2026, 3, 31), client=client())
    assert first.ingest.new > 0 and second.ingest.new == 0
    runs = ctx.db.query("SELECT * FROM collection_runs ORDER BY id")
    assert len(runs) == 2 and runs[0]["status"] in {"succeeded", "partial"}
    assert TOKEN not in str(ctx.db.query("SELECT * FROM collection_runs"))
    row = ctx.db.query_one("SELECT * FROM evidence_records WHERE source_type = 'github_commit'")
    assert row["repository"] == "acme/pas-mis" and row["project_id"] is not None


def test_missing_token_is_reported(ctx):
    ctx.settings = ctx.settings.model_copy(update={"github_token": None})
    outcome = run_github_collection(ctx, date(2026, 3, 1), date(2026, 3, 31))
    assert outcome.status == "failed"
    assert "GITHUB_TOKEN" in outcome.issues[0].message
