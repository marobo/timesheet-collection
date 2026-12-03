"""Project mapping configuration and evidence classification.

``config/project_mapping.json`` is the editable source of truth for which
payroll tracking category ("project") GitHub repositories and calendar keywords
belong to. Classification is deliberately conservative: a record is only
assigned to a project when exactly one project matches. Multiple matches are
``ambiguous`` and no match is ``unmapped``; both require manual review.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, ValidationError, field_validator, model_validator

UNMAPPED = "Unmapped"

Classification = Literal["mapped", "unmapped", "ambiguous", "manual"]
Confidence = Literal["high", "medium", "low"]


def _clean_list(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        text = value.strip()
        if text and text.casefold() not in seen:
            seen.add(text.casefold())
            out.append(text)
    return out


class ProjectMappingEntry(BaseModel):
    # ``xero_name`` is the legacy key and is still accepted when reading mapping files.
    name: str = Field(min_length=1, validation_alias=AliasChoices("name", "xero_name"))
    github_repositories: list[str] = Field(default_factory=list)
    calendar_keywords: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    active: bool = True

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        if value.casefold() == UNMAPPED.casefold():
            raise ValueError(f"'{UNMAPPED}' is reserved and cannot be a project name")
        return value

    @field_validator("github_repositories", "calendar_keywords", "aliases")
    @classmethod
    def _clean(cls, values: list[str]) -> list[str]:
        return _clean_list(values)


class ProjectMappingConfig(BaseModel):
    projects: list[ProjectMappingEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> ProjectMappingConfig:
        names: set[str] = set()
        repos: dict[str, str] = {}
        for project in self.projects:
            key = project.name.casefold()
            if key in names:
                raise ValueError(f"Duplicate project '{project.name}'")
            names.add(key)
            for repo in project.github_repositories:
                repo_key = repo.casefold()
                if repo_key in repos and repos[repo_key] != project.name:
                    raise ValueError(
                        f"Repository pattern '{repo}' is mapped to both '{repos[repo_key]}' and '{project.name}'"
                    )
                repos[repo_key] = project.name
        return self

    def project_names(self, *, active_only: bool = True) -> list[str]:
        return [p.name for p in self.projects if p.active or not active_only]

    def get(self, name: str) -> ProjectMappingEntry | None:
        for project in self.projects:
            if project.name == name:
                return project
        return None

    def shared_keywords(self) -> dict[str, list[str]]:
        """Keywords used by more than one project (these produce ambiguity)."""
        usage: dict[str, list[str]] = {}
        for project in self.projects:
            for kw in project.calendar_keywords + project.aliases:
                usage.setdefault(kw.casefold(), []).append(project.name)
        return {k: sorted(set(v)) for k, v in usage.items() if len(set(v)) > 1}


def load_mapping(path: Path) -> ProjectMappingConfig:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"Mapping file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Mapping file is not valid JSON ({exc.msg} at line {exc.lineno})") from exc
    try:
        return ProjectMappingConfig.model_validate(data)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc


def save_mapping(path: Path, config: ProjectMappingConfig) -> None:
    """Atomically write the mapping file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".mapping-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class ClassificationResult:
    project: str | None
    classification: Classification
    confidence: Confidence
    reason: str
    candidates: tuple[str, ...] = field(default_factory=tuple)


def _keyword_regex(keyword: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + re.escape(keyword) + r"(?!\w)", re.IGNORECASE)


class Classifier:
    """Classify evidence into projects using the mapping configuration."""

    def __init__(self, config: ProjectMappingConfig) -> None:
        self.config = config
        self._keywords: list[tuple[str, str, re.Pattern[str]]] = []
        for project in config.projects:
            if not project.active:
                continue
            for kw in project.calendar_keywords + project.aliases:
                self._keywords.append((project.name, kw, _keyword_regex(kw)))

    def classify_repository(self, full_name: str) -> ClassificationResult:
        """Classify a GitHub repository (``org/repo``)."""
        full = full_name.casefold()
        short = full.split("/", 1)[-1]
        matches: dict[str, str] = {}
        for project in self.config.projects:
            if not project.active:
                continue
            for pattern in project.github_repositories:
                pat = pattern.casefold()
                target = full if "/" in pat else short
                if fnmatch.fnmatchcase(target, pat):
                    matches.setdefault(project.name, pattern)
        if len(matches) == 1:
            project, pattern = next(iter(matches.items()))
            return ClassificationResult(project, "mapped", "high", f"Repository matches mapping '{pattern}'", (project,))
        if len(matches) > 1:
            names = tuple(sorted(matches))
            return ClassificationResult(None, "ambiguous", "low", f"Repository matches several projects: {', '.join(names)}", names)
        return ClassificationResult(None, "unmapped", "low", f"No project mapping for repository '{full_name}'")

    def classify_text(self, title: str, description: str | None = None) -> ClassificationResult:
        """Classify calendar text by keyword. Title matches outrank description matches."""
        title_hits = self._hits(title)
        if len(title_hits) == 1:
            project, kws = next(iter(title_hits.items()))
            return ClassificationResult(project, "mapped", "medium", f"Title matches keyword(s): {', '.join(kws)}", (project,))
        if len(title_hits) > 1:
            names = tuple(sorted(title_hits))
            return ClassificationResult(None, "ambiguous", "low", f"Title matches several projects: {', '.join(names)}", names)
        desc_hits = self._hits(description or "")
        if len(desc_hits) == 1:
            project, kws = next(iter(desc_hits.items()))
            return ClassificationResult(
                project, "mapped", "low", f"Only the description matches keyword(s): {', '.join(kws)}", (project,)
            )
        if len(desc_hits) > 1:
            names = tuple(sorted(desc_hits))
            return ClassificationResult(None, "ambiguous", "low", f"Description matches several projects: {', '.join(names)}", names)
        return ClassificationResult(None, "unmapped", "low", "No calendar keyword matched")

    def _hits(self, text: str) -> dict[str, list[str]]:
        hits: dict[str, list[str]] = {}
        if not text:
            return hits
        for project, kw, regex in self._keywords:
            if regex.search(text):
                hits.setdefault(project, []).append(kw)
        return hits
