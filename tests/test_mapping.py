from __future__ import annotations

import json

import pytest

from core.mapping import UNMAPPED, Classifier, ProjectMappingConfig, load_mapping, save_mapping
from tests.conftest import MAPPING

A = "Project - ACHIEVE (Palladium)"
B = "Project - PAS MIS - Design & Implementation"


@pytest.fixture
def classifier() -> Classifier:
    return Classifier(ProjectMappingConfig.model_validate(MAPPING))


def test_repository_mapping(classifier):
    assert classifier.classify_repository("acme/pas-mis").project == B
    assert classifier.classify_repository("ACME/Achieve-Portal").project == A  # wildcard, case-insensitive
    result = classifier.classify_repository("acme/website")
    assert result.classification == "unmapped" and result.project is None


def test_repository_short_name_pattern():
    config = ProjectMappingConfig.model_validate(
        {"projects": [{"name": "X", "github_repositories": ["tools"]}]}
    )
    assert Classifier(config).classify_repository("any-org/tools").project == "X"


def test_ambiguous_repository_is_not_assigned():
    config = ProjectMappingConfig.model_validate(
        {"projects": [{"name": "X", "github_repositories": ["acme/*"]},
                      {"name": "Y", "github_repositories": ["acme/api"]}]}
    )
    result = Classifier(config).classify_repository("acme/api")
    assert result.classification == "ambiguous"
    assert result.project is None
    assert set(result.candidates) == {"X", "Y"}


def test_keyword_word_boundaries(classifier):
    assert classifier.classify_text("PAS MIS sprint review").project == B
    assert classifier.classify_text("MIS sync").project == B
    assert classifier.classify_text("Mission planning").classification == "unmapped"
    assert classifier.classify_text("Liga Inan workshop").project == A


def test_ambiguous_keywords_need_review(classifier):
    result = classifier.classify_text("ACHIEVE and PAS MIS alignment")
    assert result.classification == "ambiguous"
    assert result.project is None


def test_description_only_match_is_low_confidence(classifier):
    result = classifier.classify_text("Weekly call", "Agenda: ACHIEVE reporting")
    assert result.project == A
    assert result.confidence == "low"


def test_inactive_project_not_matched():
    config = ProjectMappingConfig.model_validate(
        {"projects": [{"name": "X", "calendar_keywords": ["foo"], "active": False}]}
    )
    assert Classifier(config).classify_text("foo").project is None


def test_config_validation():
    with pytest.raises(ValueError):
        ProjectMappingConfig.model_validate({"projects": [{"name": "X"}, {"name": "x"}]})
    with pytest.raises(ValueError):
        ProjectMappingConfig.model_validate({"projects": [{"name": UNMAPPED}]})
    with pytest.raises(ValueError):
        ProjectMappingConfig.model_validate(
            {"projects": [{"name": "X", "github_repositories": ["a/b"]},
                          {"name": "Y", "github_repositories": ["a/b"]}]}
        )


def test_shared_keywords_reported():
    config = ProjectMappingConfig.model_validate(
        {"projects": [{"name": "X", "calendar_keywords": ["MIS"]}, {"name": "Y", "calendar_keywords": ["mis"]}]}
    )
    assert config.shared_keywords() == {"mis": ["X", "Y"]}


def test_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "m.json"
    config = ProjectMappingConfig.model_validate(MAPPING)
    save_mapping(path, config)
    assert load_mapping(path) == config
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        load_mapping(path)


def test_shipped_mapping_file_is_valid():
    from core.settings import PROJECT_ROOT

    config = load_mapping(PROJECT_ROOT / "config" / "project_mapping.json")
    assert A in config.project_names()
    assert json.loads((PROJECT_ROOT / "config" / "project_mapping.json").read_text())["projects"]


def test_legacy_xero_name_key_is_accepted_and_saved_as_name(tmp_path):
    path = tmp_path / "m.json"
    path.write_text(json.dumps({"projects": [{"xero_name": "Legacy", "github_repositories": ["a/b"]}]}), encoding="utf-8")
    config = load_mapping(path)
    assert config.project_names() == ["Legacy"]
    save_mapping(path, config)
    saved = json.loads(path.read_text(encoding="utf-8"))["projects"][0]
    assert saved["name"] == "Legacy" and "xero_name" not in saved
