import logging
import shutil
from pathlib import Path

from surveillance.database import EventDatabase

LOGGER = logging.getLogger(__name__)
DISK_CLEANUP_THRESHOLD_PERCENT = 90.0
DISK_CLEANUP_TARGET_PERCENT = 70.0


def _disk_usage_percent(storage_dir: Path) -> float:
    usage = shutil.disk_usage(storage_dir)
    if usage.total <= 0:
        raise RuntimeError(f"Unable to determine disk capacity for {storage_dir}.")
    return usage.used / usage.total * 100


def cleanup_for_disk_space(storage_dir: Path, database: EventDatabase) -> int:
    usage_percent = _disk_usage_percent(storage_dir)
    if usage_percent < DISK_CLEANUP_THRESHOLD_PERCENT:
        LOGGER.info(
            "Disk cleanup not needed storage=%s usage_percent=%.1f threshold_percent=%.1f",
            storage_dir,
            usage_percent,
            DISK_CLEANUP_THRESHOLD_PERCENT,
        )
        return 0

    storage_root = storage_dir.resolve()
    removed_count = 0
    while usage_percent > DISK_CLEANUP_TARGET_PERCENT:
        event = database.remove_oldest_event()
        if event is None:
            LOGGER.warning(
                "Disk usage remains above cleanup target after removing all recordings: "
                "storage=%s usage_percent=%.1f target_percent=%.1f",
                storage_dir,
                usage_percent,
                DISK_CLEANUP_TARGET_PERCENT,
            )
            break
        removed_count += 1
        for key in ("video_path", "thumbnail_path"):
            path = (storage_root / event[key]).resolve()
            if not path.is_relative_to(storage_root):
                LOGGER.error(
                    "Event %s references media outside storage; refusing to remove %s.",
                    event["id"],
                    path,
                )
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                LOGGER.exception("Unable to remove old event media path=%s", path)
        usage_percent = _disk_usage_percent(storage_dir)

    LOGGER.info(
        "Disk cleanup removed %s oldest event(s); storage=%s usage_percent=%.1f",
        removed_count,
        storage_dir,
        usage_percent,
    )
    return removed_count
