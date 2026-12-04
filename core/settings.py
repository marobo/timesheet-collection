"""Application configuration loaded from environment variables / `.env`.

Secrets (the GitHub token) are only ever read from the environment and are
held as ``SecretStr`` so they are not printed by accident. Non-secret
preferences edited in the dashboard are stored in the ``app_settings`` table
and layered on top of the environment values by :func:`load_settings`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from core.timeutils import DEFAULT_TIMEZONE, DEFAULT_WORKDAY_MINUTES, WEEKDAY_NAMES, get_zone

if TYPE_CHECKING:
    from models.database import Database

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Streamlit Community Cloud checks apps out under /mount/src.
_ON_STREAMLIT_CLOUD = PROJECT_ROOT.as_posix().startswith("/mount/src/")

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
    # Contents of an authorised google_token.json, for hosts where the browser
    # consent flow cannot run (e.g. Streamlit Community Cloud secrets).
    google_token_json: SecretStr | None = None
    google_calendar_ids: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["primary"])

    app_timezone: str = DEFAULT_TIMEZONE

    database_path: Path = PROJECT_ROOT / "data" / "timesheet.db"
    project_mapping_file: Path = PROJECT_ROOT / "config" / "project_mapping.json"

    workday_minutes: int = Field(DEFAULT_WORKDAY_MINUTES, gt=0, le=24 * 60)
    # Legacy XERO_* environment variable names are still accepted.
    hours_format: Literal["decimal", "hhmm"] = Field(
        "decimal", validation_alias=AliasChoices("hours_format", "xero_hours_format")
    )
    hours_decimal_places: int = Field(
        2, ge=0, le=4, validation_alias=AliasChoices("hours_decimal_places", "xero_decimal_places")
    )
    hours_rounding_strategy: Literal["balance_daily", "per_entry"] = Field(
        "balance_daily", validation_alias=AliasChoices("hours_rounding_strategy", "xero_rounding_strategy")
    )
    week_end_weekday: int = Field(6, validation_alias=AliasChoices("week_end_weekday", "xero_week_end_weekday"))

    allocation_use_calendar_durations: bool = True
    allocation_remainder_to_single_project: bool = True

    # Hosted deployment: no browser OAuth flow, and local storage is ephemeral.
    cloud_deployment: bool = _ON_STREAMLIT_CLOUD

    @field_validator("github_organizations", "google_calendar_ids", mode="before")
    @classmethod
    def _split_lists(cls, value: Any) -> Any:
        return _split_csv(value)

    @field_validator(
        "google_oauth_client_file",
        "google_token_file",
        "database_path",
        "project_mapping_file",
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

    @field_validator("week_end_weekday", mode="before")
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

    @field_validator("week_end_weekday")
    @classmethod
    def _weekday_range(cls, value: int) -> int:
        if not 0 <= value <= 6:
            raise ValueError("WEEK_END_WEEKDAY must be 0-6 (Monday=0) or a weekday name")
        return value

    @property
    def has_github_token(self) -> bool:
        return bool(self.github_token and self.github_token.get_secret_value().strip())

    @property
    def has_google_token_json(self) -> bool:
        return bool(self.google_token_json and self.google_token_json.get_secret_value().strip())

    def secret_values(self) -> list[str]:
        """Values that must be redacted from logs and UI messages."""
        values = [self.github_token.get_secret_value()] if self.has_github_token else []
        if self.has_google_token_json:
            raw = self.google_token_json.get_secret_value()  # type: ignore[union-attr]
            try:
                info = json.loads(raw)
            except ValueError:
                info = {}
            values.extend(str(info[k]) for k in ("token", "refresh_token", "client_secret") if info.get(k))
        return values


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
            ConfigIssue("warning", "GitHub", "GITHUB_TOKEN is not set. Add a read-only token to .env (or the app's secrets) to collect GitHub evidence.")
        )
    if not settings.github_organizations:
        issues.append(
            ConfigIssue("warning", "GitHub", "No GitHub organizations configured (GITHUB_ORGANIZATIONS or Configuration page).")
        )
    if settings.has_google_token_json:
        try:
            json.loads(settings.google_token_json.get_secret_value())  # type: ignore[union-attr]
        except ValueError:
            issues.append(ConfigIssue("error", "Google Calendar", "GOOGLE_TOKEN_JSON is not valid JSON."))
    elif settings.cloud_deployment:
        issues.append(
            ConfigIssue(
                "warning",
                "Google Calendar",
                "GOOGLE_TOKEN_JSON is not set. Authorise locally, then paste secrets/google_token.json into the app's secrets.",
            )
        )
    elif settings.google_oauth_client_file is None:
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
    if settings.workday_minutes != DEFAULT_WORKDAY_MINUTES:
        issues.append(
            ConfigIssue("warning", "Schedule", f"WORKDAY_MINUTES is {settings.workday_minutes}, not the standard 470.")
        )
    return issues
