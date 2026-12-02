"""GitHub REST API evidence collector (read-only).

Collects activity by the *authenticated* user (resolved via ``GET /user``)
in repositories owned by the configured organizations:

* commits authored by the user (per repository, default branch),
* pull requests opened / merged / closed by the user,
* reviews submitted by the user,
* optionally issues opened and issue comments by the user.

No repository is cloned and no source code is downloaded. Activity never
implies a number of hours; it is only evidence of which project was worked on.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests

from collectors import CollectionIssue, ProgressCallback, noop_progress
from core.redaction import redact
from core.timeutils import local_date, local_day_bounds, parse_iso_datetime
from models.schemas import EvidenceIn

log = logging.getLogger(__name__)

SEARCH_RESULT_CAP = 1000


class GitHubError(Exception):
    pass


class GitHubAuthError(GitHubError):
    pass


class GitHubPermissionError(GitHubError):
    pass


class GitHubNotFoundError(GitHubError):
    pass


class GitHubRateLimitError(GitHubError):
    def __init__(self, message: str, reset_at: datetime | None = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


class GitHubClient:
    """Minimal GitHub REST client with pagination, retries, and rate-limit handling."""

    def __init__(
        self,
        token: str,
        *,
        api_url: str = "https://api.github.com",
        timeout: int = 30,
        max_rate_limit_wait: int = 90,
        max_retries: int = 3,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token:
            raise GitHubAuthError("GITHUB_TOKEN is not configured")
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.max_rate_limit_wait = max_rate_limit_wait
        self.max_retries = max_retries
        self.sleep = sleep
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "xero-timesheet-assistant",
            }
        )

    def _safe(self, text: str) -> str:
        return redact(text, [self._token])

    def _wait_for_rate_limit(self, response: requests.Response) -> bool:
        """Sleep if a rate limit resets soon enough. Returns True if retried."""
        retry_after = response.headers.get("Retry-After")
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")
        wait: float | None = None
        reset_at: datetime | None = None
        if retry_after and retry_after.isdigit():
            wait = float(retry_after)
        elif remaining == "0" and reset and reset.isdigit():
            reset_at = datetime.fromtimestamp(int(reset)).astimezone()
            wait = max(0.0, int(reset) - time.time()) + 1
        else:
            return False
        if wait > self.max_rate_limit_wait:
            raise GitHubRateLimitError(
                f"GitHub rate limit reached; resets in about {int(wait)}s. Try again later.", reset_at
            )
        log.info("GitHub rate limit hit; waiting %.0fs", wait)
        self.sleep(wait)
        return True

    def request(self, url: str, params: dict[str, Any] | None = None) -> requests.Response:
        full_url = url if url.startswith("http") else f"{self.api_url}{url}"
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self.session.get(
                    full_url,
                    params=params,
                    timeout=self.timeout,
                    headers={"Authorization": f"Bearer {self._token}"},
                )
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise GitHubError(self._safe(f"Network error contacting GitHub: {exc}")) from None
                self.sleep(2**attempt)
                continue
            status = response.status_code
            if status in (403, 429) and self._wait_for_rate_limit(response):
                continue
            if status >= 500 and attempt < self.max_retries:
                self.sleep(2**attempt)
                continue
            if status == 401:
                raise GitHubAuthError("GitHub rejected the token (401). Check GITHUB_TOKEN is valid and not expired.")
            if status == 403:
                raise GitHubPermissionError(self._safe(f"Permission denied for {full_url}: {self._message(response)}"))
            if status == 404:
                raise GitHubNotFoundError(f"Not found or not accessible: {full_url.replace(self.api_url, '')}")
            if status == 422:
                raise GitHubError(f"GitHub rejected the query (422): {self._message(response)}")
            if status >= 400 and status != 409:
                raise GitHubError(f"GitHub error {status}: {self._message(response)}")
            return response

    @staticmethod
    def _message(response: requests.Response) -> str:
        try:
            return str(response.json().get("message", ""))[:300]
        except ValueError:
            return response.text[:300]

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request(path, params).json()

    def paginate(self, path: str, params: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
        """Iterate over a list endpoint following ``Link: rel="next"`` headers."""
        params = {"per_page": 100, **(params or {})}
        url: str | None = path
        while url:
            response = self.request(url, params)
            if response.status_code == 409:  # empty repository
                return
            data = response.json()
            if not isinstance(data, list):
                raise GitHubError(f"Expected a list from {path}")
            yield from data
            url = response.links.get("next", {}).get("url")
            params = None  # the next URL already contains the query string

    def search_issues(self, query: str, issues: list[CollectionIssue] | None = None) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] | None = {"q": query, "per_page": 100}
        url: str | None = "/search/issues"
        first = True
        while url:
            response = self.request(url, params)
            data = response.json()
            if first and data.get("total_count", 0) > SEARCH_RESULT_CAP and issues is not None:
                issues.append(
                    CollectionIssue("search", f"Search returned more than {SEARCH_RESULT_CAP} results; narrow the date range.")
                )
            if data.get("incomplete_results") and issues is not None:
                issues.append(CollectionIssue("search", "GitHub reported incomplete search results (timeout)."))
            first = False
            yield from data.get("items", [])
            url = response.links.get("next", {}).get("url")
            params = None

    def authenticated_user(self) -> dict[str, Any]:
        return self.get_json("/user")


@dataclass
class GitHubCollectionResult:
    login: str
    records: list[EvidenceIn] = field(default_factory=list)
    issues: list[CollectionIssue] = field(default_factory=list)
    repositories: list[str] = field(default_factory=list)
    complete: bool = True


def _repo_from_api_url(url: str) -> str:
    parts = url.rstrip("/").split("/")
    return f"{parts[-2]}/{parts[-1]}"


def _first_line(text: str, limit: int = 200) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else "(no message)"
    return line if len(line) <= limit else line[: limit - 1] + "…"


class GitHubCollector:
    def __init__(
        self,
        client: GitHubClient,
        organizations: list[str],
        tz: ZoneInfo,
        *,
        expected_username: str | None = None,
        include_issues: bool = True,
    ) -> None:
        self.client = client
        self.organizations = [o.strip() for o in organizations if o.strip()]
        self.tz = tz
        self.expected_username = expected_username
        self.include_issues = include_issues

    def test_connection(self) -> dict[str, Any]:
        """Return the authenticated login and organizations visible to the token."""
        user = self.client.authenticated_user()
        orgs: dict[str, str] = {}
        for org in self.organizations:
            try:
                self.client.get_json(f"/orgs/{org}")
                orgs[org] = "accessible"
            except GitHubError as exc:
                orgs[org] = str(exc)
        return {"login": user.get("login"), "organizations": orgs}

    def collect(self, start: date, end: date, progress: ProgressCallback = noop_progress) -> GitHubCollectionResult:
        if end < start:
            raise ValueError("end date is before start date")
        start_dt, _ = local_day_bounds(start, self.tz)
        _, end_dt = local_day_bounds(end, self.tz)
        user = self.client.authenticated_user()
        login = user["login"]
        result = GitHubCollectionResult(login=login)
        if self.expected_username and self.expected_username.casefold() != login.casefold():
            result.issues.append(
                CollectionIssue(
                    "user",
                    f"GITHUB_USERNAME is '{self.expected_username}' but the token belongs to '{login}'. "
                    "Activity is filtered by the token's user.",
                )
            )
        in_range = lambda dt: start_dt <= dt < end_dt  # noqa: E731
        span = f"{start_dt.isoformat()}..{(end_dt - timedelta(seconds=1)).isoformat()}"
        orgs = self.organizations
        for index, org in enumerate(orgs):
            base = index / max(len(orgs), 1)
            step = 1 / max(len(orgs), 1)
            try:
                progress(f"{org}: listing repositories", base)
                repos = self._org_repos(org, result)
                progress(f"{org}: {len(repos)} repositories; collecting commits", base + step * 0.1)
                for r_index, repo in enumerate(repos):
                    progress(f"{org}: commits in {repo['full_name']}", base + step * (0.1 + 0.5 * r_index / max(len(repos), 1)))
                    self._collect_commits(repo, login, start_dt, end_dt, in_range, result)
                progress(f"{org}: pull requests", base + step * 0.65)
                self._collect_pull_requests(org, login, span, in_range, result)
                progress(f"{org}: reviews", base + step * 0.8)
                self._collect_reviews(org, login, span, in_range, result)
                if self.include_issues:
                    progress(f"{org}: issues", base + step * 0.9)
                    self._collect_issues(org, login, span, start_dt, in_range, result)
            except GitHubRateLimitError as exc:
                result.issues.append(CollectionIssue(org, str(exc), "error"))
                result.complete = False
                break
            except GitHubAuthError:
                raise
            except GitHubError as exc:
                result.issues.append(CollectionIssue(org, str(exc), "error"))
                result.complete = False
        progress("GitHub collection finished", 1.0)
        return result

    # -- collectors ---------------------------------------------------------
    def _org_repos(self, org: str, result: GitHubCollectionResult) -> list[dict[str, Any]]:
        repos = []
        for repo in self.client.paginate(f"/orgs/{org}/repos", {"type": "all", "sort": "pushed"}):
            owner = (repo.get("owner") or {}).get("login", "")
            if owner.casefold() != org.casefold():
                continue  # organization-owned repositories only
            repos.append(repo)
            result.repositories.append(repo["full_name"])
        return repos

    def _collect_commits(self, repo: dict[str, Any], login: str, start_dt: datetime, end_dt: datetime, in_range, result) -> None:
        pushed_at = repo.get("pushed_at")
        if pushed_at and parse_iso_datetime(pushed_at) < start_dt:
            return  # no pushes since the period started
        full = repo["full_name"]
        org = full.split("/")[0]
        params = {
            "author": login,
            "since": (start_dt - timedelta(days=1)).isoformat(),
            "until": (end_dt + timedelta(days=1)).isoformat(),
        }
        try:
            for item in self.client.paginate(f"/repos/{full}/commits", params):
                commit = item.get("commit") or {}
                authored = (commit.get("author") or {}).get("date")
                if not authored:
                    continue
                when = parse_iso_datetime(authored)
                if not in_range(when):
                    continue
                author_login = (item.get("author") or {}).get("login")
                if author_login and author_login.casefold() != login.casefold():
                    continue
                sha = item["sha"]
                message = commit.get("message") or ""
                result.records.append(
                    EvidenceIn(
                        source_type="github_commit",
                        source_id=f"{full}@{sha}",
                        dedupe_key=f"github_commit:{sha}",
                        organization=org,
                        repository=full,
                        occurred_at=when,
                        activity_date=local_date(when, self.tz),
                        title=f"Commit: {_first_line(message)}",
                        description=message[:500] or None,
                        url=item.get("html_url"),
                        metadata={"sha": sha, "author_login": author_login},
                    )
                )
        except (GitHubPermissionError, GitHubNotFoundError) as exc:
            result.issues.append(CollectionIssue(full, f"Skipped repository: {exc}"))

    def _collect_pull_requests(self, org: str, login: str, span: str, in_range, result) -> None:
        query = f"is:pr org:{org} author:{login} updated:{span}"
        for item in self.client.search_issues(query, result.issues):
            full = _repo_from_api_url(item["repository_url"])
            number = item["number"]
            pr = item.get("pull_request") or {}
            events = [("opened", item.get("created_at"))]
            if pr.get("merged_at"):
                events.append(("merged", pr["merged_at"]))
            elif item.get("closed_at"):
                events.append(("closed", item["closed_at"]))
            for kind, stamp in events:
                if not stamp:
                    continue
                when = parse_iso_datetime(stamp)
                if not in_range(when):
                    continue
                result.records.append(
                    EvidenceIn(
                        source_type="github_pull_request",
                        source_id=f"{full}#{number}:{kind}",
                        dedupe_key=f"github_pull_request:{full}#{number}:{kind}",
                        organization=org,
                        repository=full,
                        occurred_at=when,
                        activity_date=local_date(when, self.tz),
                        title=f"PR #{number} {kind}: {_first_line(item.get('title', ''))}",
                        url=item.get("html_url"),
                        metadata={"number": number, "event": kind, "state": item.get("state")},
                    )
                )

    def _collect_reviews(self, org: str, login: str, span: str, in_range, result) -> None:
        query = f"is:pr org:{org} reviewed-by:{login} updated:{span}"
        for item in self.client.search_issues(query, result.issues):
            full = _repo_from_api_url(item["repository_url"])
            number = item["number"]
            try:
                reviews = list(self.client.paginate(f"/repos/{full}/pulls/{number}/reviews"))
            except (GitHubPermissionError, GitHubNotFoundError) as exc:
                result.issues.append(CollectionIssue(f"{full}#{number}", f"Could not read reviews: {exc}"))
                continue
            for review in reviews:
                reviewer = (review.get("user") or {}).get("login", "")
                submitted = review.get("submitted_at")
                if reviewer.casefold() != login.casefold() or not submitted or review.get("state") == "PENDING":
                    continue
                when = parse_iso_datetime(submitted)
                if not in_range(when):
                    continue
                result.records.append(
                    EvidenceIn(
                        source_type="github_review",
                        source_id=f"{full}#{number}:review:{review['id']}",
                        dedupe_key=f"github_review:{review['id']}",
                        organization=org,
                        repository=full,
                        occurred_at=when,
                        activity_date=local_date(when, self.tz),
                        title=f"Review ({review.get('state', '').lower()}) on PR #{number}: {_first_line(item.get('title', ''))}",
                        url=review.get("html_url") or item.get("html_url"),
                        metadata={"number": number, "review_id": review["id"], "state": review.get("state")},
                    )
                )

    def _collect_issues(self, org: str, login: str, span: str, start_dt: datetime, in_range, result) -> None:
        for item in self.client.search_issues(f"is:issue org:{org} author:{login} created:{span}", result.issues):
            full = _repo_from_api_url(item["repository_url"])
            when = parse_iso_datetime(item["created_at"])
            if not in_range(when):
                continue
            result.records.append(
                EvidenceIn(
                    source_type="github_issue",
                    source_id=f"{full}#{item['number']}:opened",
                    dedupe_key=f"github_issue:{full}#{item['number']}:opened",
                    organization=org,
                    repository=full,
                    occurred_at=when,
                    activity_date=local_date(when, self.tz),
                    title=f"Issue #{item['number']} opened: {_first_line(item.get('title', ''))}",
                    url=item.get("html_url"),
                    metadata={"number": item["number"]},
                )
            )
        for item in self.client.search_issues(f"is:issue org:{org} commenter:{login} updated:{span}", result.issues):
            full = _repo_from_api_url(item["repository_url"])
            number = item["number"]
            try:
                comments = self.client.paginate(
                    f"/repos/{full}/issues/{number}/comments", {"since": start_dt.isoformat()}
                )
                for comment in comments:
                    author = (comment.get("user") or {}).get("login", "")
                    if author.casefold() != login.casefold():
                        continue
                    when = parse_iso_datetime(comment["created_at"])
                    if not in_range(when):
                        continue
                    result.records.append(
                        EvidenceIn(
                            source_type="github_issue_comment",
                            source_id=f"{full}#{number}:comment:{comment['id']}",
                            dedupe_key=f"github_issue_comment:{comment['id']}",
                            organization=org,
                            repository=full,
                            occurred_at=when,
                            activity_date=local_date(when, self.tz),
                            title=f"Comment on issue #{number}: {_first_line(item.get('title', ''))}",
                            url=comment.get("html_url"),
                            metadata={"number": number, "comment_id": comment["id"]},
                        )
                    )
            except (GitHubPermissionError, GitHubNotFoundError) as exc:
                result.issues.append(CollectionIssue(f"{full}#{number}", f"Could not read comments: {exc}"))
