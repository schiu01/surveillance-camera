import json
import logging
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from surveillance.config import Settings
from surveillance.database import EventDatabase
from surveillance.logging_config import configure_logging
from surveillance.time_utils import server_timezone_name

LOGGER = logging.getLogger(__name__)


def generate_report(
    database: EventDatabase,
    output_path: Path,
    snapshot_day: str | None = None,
) -> dict[str, Any]:
    if snapshot_day is None:
        snapshot_day = (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()
    database.save_daily_analytics(snapshot_day)
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "timezone": server_timezone_name(),
        "daily_snapshot_date": snapshot_day,
        **database.surveillance_statistics(),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as report_file:
            temporary_path = report_file.name
            json.dump(report, report_file, indent=2)
            report_file.write("\n")
        os.replace(temporary_path, output_path)
    except OSError:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                LOGGER.exception("Unable to remove temporary report file %s.", temporary_path)
        raise
    LOGGER.info("Generated surveillance analytics report path=%s", output_path)
    return report


def main() -> None:
    settings = Settings.from_env()
    configure_logging(settings.storage_dir)
    database = EventDatabase(settings.database_path)
    output_path = settings.storage_dir / "reports" / "surveillance-analytics.json"
    generate_report(database, output_path)


if __name__ == "__main__":
    main()
