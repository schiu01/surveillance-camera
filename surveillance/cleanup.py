import fcntl
import logging
import math
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from surveillance.database import DEFAULT_CLEANUP_SETTINGS, EventDatabase
from surveillance.snapshots import (
    oldest_snapshot_hour, remove_snapshot_hour, remove_snapshots_older_than,
)

LOGGER = logging.getLogger(__name__)
# Kept for callers that import the historical defaults.
DISK_CLEANUP_THRESHOLD_PERCENT = DEFAULT_CLEANUP_SETTINGS["threshold_percent"]
DISK_CLEANUP_TARGET_PERCENT = DEFAULT_CLEANUP_SETTINGS["target_percent"]
LOCK_FILE_NAME = ".cleanup.lock"


class CleanupAlreadyRunning(RuntimeError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def disk_usage(storage_dir: Path) -> dict[str, float | int]:
    usage = shutil.disk_usage(storage_dir)
    if usage.total <= 0:
        raise RuntimeError(f"Unable to determine disk capacity for {storage_dir}.")
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "used_percent": round(usage.used / usage.total * 100, 2),
    }


def _disk_usage_percent(storage_dir: Path) -> float:
    return float(disk_usage(storage_dir)["used_percent"])


def validate_cleanup_settings(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Cleanup settings must be an object.")
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("Cleanup enabled must be true or false.")
    values = {}
    for key, label in (("threshold_percent", "Start cleanup at"), ("target_percent", "Clean down to")):
        value = payload.get(key, DEFAULT_CLEANUP_SETTINGS[key])
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{label} must be a number.")
        values[key] = round(float(value), 1)
    if not 50 <= values["threshold_percent"] <= 99:
        raise ValueError("Start cleanup at must be between 50% and 99% disk usage.")
    if not 10 <= values["target_percent"] <= values["threshold_percent"] - 5:
        raise ValueError("Clean down to must be at least 10% and at least 5 points below the start level.")
    max_age_days = payload.get("max_age_days", 0)
    if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or not 0 <= max_age_days <= 3650:
        raise ValueError("Maximum recording age must be a whole number of days from 0 (off) to 3650.")
    return {"enabled": enabled, **values, "max_age_days": max_age_days}


class _CleanupLock:
    """Process-wide lock so the hourly cron run and a manual UI run never overlap."""

    def __init__(self, storage_dir: Path):
        self.path = storage_dir / LOCK_FILE_NAME
        self.handle = None

    def __enter__(self):
        self.handle = self.path.open("a")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.handle.close()
            raise CleanupAlreadyRunning("A disk cleanup is already running.") from error
        return self

    def __exit__(self, *_exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


def cleanup_running(storage_dir: Path) -> bool:
    try:
        with _CleanupLock(storage_dir):
            return False
    except CleanupAlreadyRunning:
        return True


def _remove_event_media(storage_root: Path, event: dict[str, Any]) -> tuple[int, int]:
    """Delete an event's video and thumbnail; return (files removed, bytes freed)."""
    files_removed = bytes_freed = 0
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
            size = path.stat().st_size
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            LOGGER.exception("Unable to remove old event media path=%s", path)
            continue
        files_removed += 1
        bytes_freed += size
    return files_removed, bytes_freed


def run_cleanup(
    storage_dir: Path,
    database: EventDatabase,
    trigger: str = "scheduled",
) -> dict[str, Any]:
    """Run one cleanup pass using the settings stored in the database and record the result.

    Scheduled runs are skipped while cleanup is disabled; manual runs always apply the rules.
    Raises CleanupAlreadyRunning if another run holds the lock.
    """
    settings = database.load_cleanup_settings()
    started = time.monotonic()
    run: dict[str, Any] = {
        "started_at": _utc_now(),
        "trigger": trigger,
        "status": "completed",
        "reason": "",
        "events_removed": 0,
        "files_removed": 0,
        "bytes_freed": 0,
        "snapshots_removed": 0,
        "threshold_percent": settings["threshold_percent"],
        "target_percent": settings["target_percent"],
        "max_age_days": settings["max_age_days"],
        "error": None,
    }
    with _CleanupLock(storage_dir):
        before = disk_usage(storage_dir)
        run.update(
            total_bytes=before["total_bytes"],
            used_bytes_before=before["used_bytes"],
            used_percent_before=before["used_percent"],
        )
        after = before
        storage_root = storage_dir.resolve()
        try:
            reasons = []
            # Snapshot retention is the snapshot feature's own rule, so it applies on every run.
            retention_days = database.load_snapshot_settings()["retention_days"]
            files, freed = remove_snapshots_older_than(
                storage_dir, time.time() - retention_days * 86400
            )
            if files:
                run["snapshots_removed"] += files
                run["files_removed"] += files
                run["bytes_freed"] += freed
                reasons.append(f"Removed {files} timeline snapshot(s) older than {retention_days} days.")
                after = disk_usage(storage_dir)
            if trigger == "scheduled" and not settings["enabled"]:
                run.update(status="skipped")
                reasons.append("Scheduled cleanup is turned off.")
            else:
                if settings["max_age_days"]:
                    cutoff = (
                        datetime.now(timezone.utc) - timedelta(days=settings["max_age_days"])
                    ).isoformat(timespec="seconds").replace("+00:00", "Z")
                    removed_for_age = 0
                    while (event := database.remove_oldest_event(older_than=cutoff)) is not None:
                        files, freed = _remove_event_media(storage_root, event)
                        removed_for_age += 1
                        run["events_removed"] += 1
                        run["files_removed"] += files
                        run["bytes_freed"] += freed
                    if removed_for_age:
                        reasons.append(
                            f"Removed {removed_for_age} recording(s) older than {settings['max_age_days']} days."
                        )
                    after = disk_usage(storage_dir)
                usage_percent = float(after["used_percent"])
                if usage_percent < settings["threshold_percent"]:
                    reasons.append(
                        f"Disk usage {usage_percent:.1f}% is below the {settings['threshold_percent']:g}% start level."
                    )
                else:
                    removed_for_space = snapshots_for_space = 0
                    exhausted = False
                    while usage_percent > settings["target_percent"]:
                        # Remove whichever is older: the oldest recording or the oldest snapshot hour.
                        oldest_hour = oldest_snapshot_hour(storage_dir)
                        oldest_event = database.oldest_event_time()
                        if oldest_hour is not None and (
                            oldest_event is None or oldest_hour[0] < oldest_event
                        ):
                            files, freed = remove_snapshot_hour(oldest_hour[1])
                            snapshots_for_space += files
                            run["snapshots_removed"] += files
                            run["files_removed"] += files
                            run["bytes_freed"] += freed
                            usage_percent = _disk_usage_percent(storage_dir)
                            continue
                        event = database.remove_oldest_event()
                        if event is None:
                            LOGGER.warning(
                                "Disk usage remains above cleanup target after removing all recordings: "
                                "storage=%s usage_percent=%.1f target_percent=%.1f",
                                storage_dir, usage_percent, settings["target_percent"],
                            )
                            exhausted = True
                            break
                        files, freed = _remove_event_media(storage_root, event)
                        removed_for_space += 1
                        run["events_removed"] += 1
                        run["files_removed"] += files
                        run["bytes_freed"] += freed
                        usage_percent = _disk_usage_percent(storage_dir)
                    reasons.append(
                        f"Disk usage reached the {settings['threshold_percent']:g}% start level; "
                        f"removed {removed_for_space} oldest recording(s)"
                        + (f" and {snapshots_for_space} snapshot(s)" if snapshots_for_space else "")
                        + f" to get to {settings['target_percent']:g}%."
                    )
                    if exhausted:
                        reasons.append("No recordings left to remove; disk usage is still above the target.")
                    after = disk_usage(storage_dir)
            run["reason"] = " ".join(reasons)
        except Exception as error:
            LOGGER.exception("Disk cleanup failed storage=%s", storage_dir)
            run.update(status="failed", error=str(error) or error.__class__.__name__)
            after = disk_usage(storage_dir)
        run.update(
            used_bytes_after=after["used_bytes"],
            used_percent_after=after["used_percent"],
            finished_at=_utc_now(),
            duration_seconds=round(time.monotonic() - started, 2),
        )
    run["id"] = database.record_cleanup_run(run)
    LOGGER.info(
        "Disk cleanup %s trigger=%s removed_events=%s removed_files=%s freed_bytes=%s "
        "usage_before=%.1f usage_after=%.1f storage=%s reason=%s",
        run["status"], trigger, run["events_removed"], run["files_removed"], run["bytes_freed"],
        run["used_percent_before"], run["used_percent_after"], storage_dir, run["reason"],
    )
    return run


def cleanup_for_disk_space(storage_dir: Path, database: EventDatabase) -> int:
    """Scheduled entry point (cron). Returns the number of recordings removed."""
    try:
        return run_cleanup(storage_dir, database, "scheduled")["events_removed"]
    except CleanupAlreadyRunning:
        LOGGER.info("Disk cleanup skipped: another cleanup is already running. storage=%s", storage_dir)
        return 0
