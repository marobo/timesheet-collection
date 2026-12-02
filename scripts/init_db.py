"""Create or migrate the SQLite database and sync the project mapping.

Usage:  python -m scripts.init_db
"""

from __future__ import annotations

from core.settings import config_problems
from services.context import AppContext


def main() -> None:
    ctx = AppContext.create()
    print(f"Database ready at {ctx.settings.database_path} (schema version {ctx.db.schema_version()})")
    print(f"Projects synced from {ctx.settings.project_mapping_file}: {', '.join(ctx.mapping.project_names())}")
    for issue in config_problems(ctx.settings):
        print(f"[{issue.severity}] {issue.area}: {issue.message}")


if __name__ == "__main__":
    main()
