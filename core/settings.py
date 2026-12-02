"""Application configuration loaded from environment variables / `.env`.

Secrets (the GitHub token) are only ever read from the environment and are
held as ``SecretStr`` so they are not printed by accident. Non-secret
preferences edited in the dashboard are stored in the ``app_settings`` table
and layered on top of the environment values by :func:`load_settings`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from core.timeutils import DEFAULT_TIMEZONE, DEFAULT_WORKDAY_MINUTES, WEEKDAY_NAMES, get_zone

if TYPE_CHECKING:
    from models.database import Database

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Keys that may be overridden from the dashboard (never secrets).
OVERRIDABLE_KEYS: frozenset[str] = frozenset(
    {
        "github_organizations",
        "github_username",
        "github_include_issues",
        "google_calendar_ids",
        "app_timezone",
    }
)


def _split_csv(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    github_token: SecretStr | None = None
    github_organizations: Annotated[list[str], NoDecode] = Field(default_factory=list)
    github_username: str | None = None
    github_include_issues: bool = True
    github_api_url: str = "https://api.github.com"
    github_max_rate_limit_wait_seconds: int = Field(90, ge=0)
    github_request_timeout_seconds: int = Field(30, ge=1)

    google_oauth_client_file: Path | None = None
    google_token_file: Path = PROJECT_ROOT / "secrets" / "google_token.json"
    google_calendar_ids: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["primary"])

    app_timezone: str = DEFAULT_TIMEZONE
    xero_timesheet_url: str = "https://payroll.xero.com/EmployeePortal/Timesheet/Details/64288732"

    database_path: Path = PROJECT_ROOT / "data" / "timesheet.db"
    project_mapping_file: Path = PROJECT_ROOT / "config" / "project_mapping.json"
    xero_selectors_file: Path = PROJECT_ROOT / "config" / "xero_selectors.json"
    discovery_output_dir: Path = PROJECT_ROOT / "data" / "discovery"

    workday_minutes: int = Field(DEFAULT_WORKDAY_MINUTES, gt=0, le=24 * 60)
    xero_hours_format: Literal["decimal", "hhmm"] = "decimal"
    xero_decimal_places: int = Field(2, ge=0, le=4)
    xero_rounding_strategy: Literal["balance_daily", "per_entry"] = "balance_daily"
    xero_week_end_weekday: int = 6
    xero_persist_browser_profile: bool = False
    browser_profile_dir: Path = PROJECT_ROOT / "data" / "browser-profile"

    allocation_use_calendar_durations: bool = True
    allocation_remainder_to_single_project: bool = True

    @field_validator("github_organizations", "google_calendar_ids", mode="before")
    @classmethod
    def _split_lists(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator(
        "google_oauth_client_file",
        "google_token_file",
        "database_path",
        "project_mapping_file",
        "xero_selectors_file",
        "discovery_output_dir",
        "browser_profile_dir",
        mode="after",
    )
    @classmethod
    def _resolve_relative(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        value = value.expanduser()
        return value if value.is_absolute() else (PROJECT_ROOT / value).resolve()

    @field_validator("app_timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        get_zone(value)
        return value

    @field_validator("xero_timesheet_url")
    @classmethod
    def _valid_xero_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not (parsed.hostname or "").endswith("xero.com"):
            raise ValueError("XERO_TIMESHEET_URL must be an https://*.xero.com URL")
        return value

    @field_validator("xero_week_end_weekday", mode="before")
    @classmethod
    def _weekday(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip().isdigit():
            names = [n.lower() for n in WEEKDAY_NAMES]
            key = value.strip().lower()
            for index, name in enumerate(names):
                if name.startswith(key[:3]):
                    return index
            raise ValueError(f"Unknown weekday '{value}'")
        return value

    @field_validator("xero_week_end_weekday")
    @classmethod
    def _weekday_range(cls, value: int) -> int:
        if not 0 <= value <= 6:
            raise ValueError("XERO_WEEK_END_WEEKDAY must be 0-6 (Monday=0) or a weekday name")
        return value

    @property
    def has_github_token(self) -> bool:
        return bool(self.github_token and self.github_token.get_secret_value().strip())

    def secret_values(self) -> list[str]:
        """Values that must be redacted from logs and UI messages."""
        return [self.github_token.get_secret_value()] if self.has_github_token else []


@dataclass(frozen=True)
class ConfigIssue:
    severity: Literal["error", "warning"]
    area: str
    message: str


def load_settings(db: Database | None = None, **overrides: Any) -> Settings:
    """Load settings from the environment, then apply dashboard overrides."""
    base = Settings(**overrides)
    if db is None:
        return base
    stored = {k: v for k, v in db.get_app_settings().items() if k in OVERRIDABLE_KEYS}
    if not stored:
        return base
    data = base.model_dump()
    data.update(stored)
    data.update(overrides)
    return Settings(**data)


def config_problems(settings: Settings) -> list[ConfigIssue]:
    """Actionable configuration checks. Never includes secret values."""
    issues: list[ConfigIssue] = []
    if not settings.has_github_token:
        issues.append(
            ConfigIssue("warning", "GitHub", "GITHUB_TOKEN is not set. Add a read-only token to .env to collect GitHub evidence.")
        )
    if not settings.github_organizations:
        issues.append(
            ConfigIssue("warning", "GitHub", "No GitHub organizations configured (GITHUB_ORGANIZATIONS or Configuration page).")
        )
    if settings.google_oauth_client_file is None:
        issues.append(
            ConfigIssue("warning", "Google Calendar", "GOOGLE_OAUTH_CLIENT_FILE is not set. See README > Google Calendar OAuth.")
        )
    elif not settings.google_oauth_client_file.is_file():
        issues.append(
            ConfigIssue(
                "error",
                "Google Calendar",
                f"OAuth client file not found at {settings.google_oauth_client_file}. Download it from Google Cloud Console.",
            )
        )
    if not settings.google_calendar_ids:
        issues.append(ConfigIssue("warning", "Google Calendar", "No calendars selected."))
    if not settings.project_mapping_file.is_file():
        issues.append(ConfigIssue("error", "Mapping", f"Project mapping file missing: {settings.project_mapping_file}"))
    else:
        from core.mapping import load_mapping

        try:
            load_mapping(settings.project_mapping_file)
        except ValueError as exc:
            issues.append(ConfigIssue("error", "Mapping", f"Project mapping is invalid: {exc}"))
    if not settings.xero_selectors_file.is_file():
        issues.append(ConfigIssue("error", "Xero", f"Xero selector profile missing: {settings.xero_selectors_file}"))
    if settings.workday_minutes != DEFAULT_WORKDAY_MINUTES:
        issues.append(
            ConfigIssue("warning", "Schedule", f"WORKDAY_MINUTES is {settings.workday_minutes}, not the standard 470.")
        )
    return issues
