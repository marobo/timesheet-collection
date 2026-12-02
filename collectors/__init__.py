"""Evidence collectors for GitHub and Google Calendar (read-only)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

ProgressCallback = Callable[[str, float | None], None]


@dataclass(frozen=True)
class CollectionIssue:
    """A non-fatal problem encountered while collecting (shown to the user)."""

    scope: str
    message: str
    severity: str = "warning"


def noop_progress(message: str, fraction: float | None = None) -> None:  # pragma: no cover - trivial
    return None
