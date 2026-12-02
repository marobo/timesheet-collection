"""Application wiring: settings, database, mapping, and services."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from core.hours import HoursFormat
from core.mapping import Classifier, ProjectMappingConfig, load_mapping, save_mapping
from core.redaction import configure_logging
from core.settings import Settings, load_settings
from core.timeutils import get_zone
from models.database import Database, init_database
from services.allocation import AllocationPolicy, AllocationService
from services.evidence import EvidenceService
from services.projects import project_id_map, sync_projects
from services.xero_browser import SelectorProfile


@dataclass
class AppContext:
    settings: Settings
    db: Database
    mapping: ProjectMappingConfig
    tz: ZoneInfo
    hours: HoursFormat

    @classmethod
    def create(cls, settings: Settings | None = None, db_path: Path | str | None = None) -> AppContext:
        base = settings or Settings()
        db = init_database(db_path or base.database_path)
        settings = settings or load_settings(db)
        configure_logging(settings.secret_values())
        mapping = load_mapping(settings.project_mapping_file)
        sync_projects(db, mapping)
        return cls(
            settings=settings,
            db=db,
            mapping=mapping,
            tz=get_zone(settings.app_timezone),
            hours=HoursFormat(settings.xero_hours_format, settings.xero_decimal_places, settings.xero_rounding_strategy),
        )

    @property
    def classifier(self) -> Classifier:
        return Classifier(self.mapping)

    @property
    def evidence(self) -> EvidenceService:
        return EvidenceService(self.db, self.classifier, project_id_map(self.db))

    @property
    def allocation(self) -> AllocationService:
        return AllocationService(
            self.db,
            tz=self.tz,
            hours=self.hours,
            workday_minutes=self.settings.workday_minutes,
            policy=AllocationPolicy(
                use_calendar_durations=self.settings.allocation_use_calendar_durations,
                remainder_to_single_project=self.settings.allocation_remainder_to_single_project,
            ),
        )

    def selector_profile(self) -> SelectorProfile:
        return SelectorProfile.load(self.settings.xero_selectors_file)

    def update_mapping(self, mapping: ProjectMappingConfig) -> int:
        """Persist a new mapping, sync projects, and reclassify evidence."""
        save_mapping(self.settings.project_mapping_file, mapping)
        self.mapping = mapping
        sync_projects(self.db, mapping)
        changed = self.evidence.reclassify_all()
        self.db.record_audit("project_mapping", None, "updated", {"projects": mapping.project_names(active_only=False)})
        return changed
