from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.settings import Settings  # noqa: E402
from services.context import AppContext  # noqa: E402

MAPPING = {
    "projects": [
        {
            "xero_name": "Project - ACHIEVE (Palladium)",
            "github_repositories": ["acme/achieve-*"],
            "calendar_keywords": ["ACHIEVE", "Liga Inan"],
        },
        {
            "xero_name": "Project - PAS MIS - Design & Implementation",
            "github_repositories": ["acme/pas-mis"],
            "calendar_keywords": ["PAS MIS", "MIS"],
        },
    ]
}


@pytest.fixture
def mapping_file(tmp_path: Path) -> Path:
    path = tmp_path / "project_mapping.json"
    path.write_text(json.dumps(MAPPING), encoding="utf-8")
    return path


@pytest.fixture
def settings(tmp_path: Path, mapping_file: Path) -> Settings:
    return Settings(
        _env_file=None,
        github_token="ghp_testtoken0123456789abcdefghijkl",
        github_organizations=["acme"],
        database_path=tmp_path / "test.db",
        project_mapping_file=mapping_file,
        xero_selectors_file=ROOT / "config" / "xero_selectors.json",
        google_token_file=tmp_path / "token.json",
        app_timezone="Asia/Dili",
    )


@pytest.fixture
def ctx(settings: Settings) -> AppContext:
    return AppContext.create(settings=settings)


@pytest.fixture
def mock_page_url() -> str:
    return (ROOT / "tests" / "fixtures" / "mock_xero_timesheet.html").as_uri()
