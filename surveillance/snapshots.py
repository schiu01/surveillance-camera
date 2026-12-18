"""Periodic timeline snapshots: small JPEG stills saved per camera, used by the Playback page
to show what a camera saw at times without a recording."""

import logging
import math
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

LOGGER = logging.getLogger(__name__)
SNAPSHOT_DIR_NAME = "snapshots"
DEFAULT_SNAPSHOT_SETTINGS = {
    "enabled": True,
    "interval_seconds": 15,
    "width": 1280,
    "quality": 70,
    "retention_days": 7,
}
SNAPSHOT_WIDTHS = (640, 960, 1280, 1920)
MAX_PENDING_WRITES = 16
_NAME_FORMAT = "%H%M%S"


def validate_snapshot_settings(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Snapshot settings must be an object.")
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("Snapshot enabled must be true or false.")
    values = {}
    for key, low, high, label in (
        ("interval_seconds", 5, 600, "Snapshot interval"),
        ("quality", 40, 95, "JPEG quality"),
        ("retention_days", 1, 365, "Snapshot retention"),
    ):
        value = payload.get(key, DEFAULT_SNAPSHOT_SETTINGS[key])
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ValueError(f"{label} must be a whole number from {low} to {high}.")
        values[key] = value
    width = payload.get("width", DEFAULT_SNAPSHOT_SETTINGS["width"])
    if width not in SNAPSHOT_WIDTHS or isinstance(width, bool):
        raise ValueError(f"Snapshot width must be one of {', '.join(map(str, SNAPSHOT_WIDTHS))} pixels.")
    return {"enabled": enabled, "width": width, **values}


def snapshot_root(storage_dir: Path) -> Path:
    return storage_dir / SNAPSHOT_DIR_NAME


def snapshot_path(storage_dir: Path, camera_id: str, timestamp: float) -> Path:
    """snapshots/<camera>/<YYYY-MM-DD>/<HH>/<HHMMSS>.jpg, in UTC so DST never collides."""
    moment = datetime.fromtimestamp(timestamp, timezone.utc)
    return (
        snapshot_root(storage_dir) / camera_id / moment.strftime("%Y-%m-%d")
        / moment.strftime("%H") / f"{moment.strftime(_NAME_FORMAT)}.jpg"
    )


def _hour_dir(storage_dir: Path, camera_id: str, moment: datetime) -> Path:
    return snapshot_root(storage_dir) / camera_id / moment.strftime("%Y-%m-%d") / moment.strftime("%H")


def _hour_snapshots(storage_dir: Path, camera_id: str, hour: datetime) -> list[tuple[float, Path]]:
    directory = _hour_dir(storage_dir, camera_id, hour)
    try:
        entries = list(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    snapshots = []
    for path in entries:
        if path.suffix != ".jpg" or len(path.stem) != 6 or not path.stem.isdigit():
            continue
        moment = hour.replace(
            minute=int(path.stem[2:4]), second=int(path.stem[4:6]), microsecond=0,
        )
        snapshots.append((moment.timestamp(), path))
    snapshots.sort()
    return snapshots


def _hours_between(start: float, end: float):
    hour = datetime.fromtimestamp(start, timezone.utc).replace(minute=0, second=0, microsecond=0)
    last = datetime.fromtimestamp(end, timezone.utc)
    while hour <= last:
        yield hour
        hour += timedelta(hours=1)


def list_snapshots(storage_dir: Path, camera_id: str, start: float, end: float) -> list[tuple[float, Path]]:
    found = []
    for hour in _hours_between(start, end):
        found.extend(item for item in _hour_snapshots(storage_dir, camera_id, hour) if start <= item[0] <= end)
    return found


def find_snapshot(
    storage_dir: Path, camera_id: str, at: float, max_distance: float,
) -> tuple[float, Path] | None:
    """Nearest snapshot to ``at`` (preferring one at or before it) within ``max_distance`` seconds."""
    candidates = list_snapshots(storage_dir, camera_id, at - max_distance, at + max_distance)
    if not candidates:
        return None
    before = [item for item in candidates if item[0] <= at]
    if before:
        return before[-1]
    return candidates[0]


def snapshot_coverage(
    storage_dir: Path, camera_id: str, start: float, end: float, max_gap: float,
) -> list[list[float]]:
    """Merge snapshot times into [start, end] spans; a gap longer than ``max_gap`` splits a span."""
    spans: list[list[float]] = []
    for timestamp, _path in list_snapshots(storage_dir, camera_id, start, end):
        if spans and timestamp - spans[-1][1] <= max_gap:
            spans[-1][1] = timestamp
        else:
            spans.append([timestamp, timestamp])
    return spans


def oldest_snapshot_hour(storage_dir: Path) -> tuple[float, Path] | None:
    """The oldest hour directory across all cameras, for space-pressure cleanup."""
    oldest = None
    root = snapshot_root(storage_dir)
    try:
        cameras = [path for path in root.iterdir() if path.is_dir()]
    except FileNotFoundError:
        return None
    for camera_dir in cameras:
        for day_dir in sorted(path for path in camera_dir.iterdir() if path.is_dir()):
            hours = sorted(path for path in day_dir.iterdir() if path.is_dir())
            if not hours:
                _remove_empty_dir(day_dir)
                continue
            try:
                moment = datetime.strptime(f"{day_dir.name} {hours[0].name}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
            except ValueError:
                break
            if oldest is None or moment.timestamp() < oldest[0]:
                oldest = (moment.timestamp(), hours[0])
            break
    return oldest


def _remove_empty_dir(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def remove_snapshot_hour(path: Path) -> tuple[int, int]:
    """Delete one hour directory of snapshots; return (files removed, bytes freed)."""
    files = freed = 0
    for item in path.glob("*.jpg"):
        try:
            size = item.stat().st_size
            item.unlink()
        except OSError:
            continue
        files += 1
        freed += size
    shutil.rmtree(path, ignore_errors=True)
    _remove_empty_dir(path.parent)
    return files, freed


def remove_snapshots_older_than(storage_dir: Path, cutoff: float) -> tuple[int, int]:
    files = freed = 0
    while (oldest := oldest_snapshot_hour(storage_dir)) is not None and oldest[0] + 3600 <= cutoff:
        removed_files, removed_bytes = remove_snapshot_hour(oldest[1])
        files += removed_files
        freed += removed_bytes
    return files, freed


def snapshot_storage_stats(storage_dir: Path) -> dict[str, Any]:
    files = total = 0
    root = snapshot_root(storage_dir)
    if root.exists():
        for path in root.rglob("*.jpg"):
            try:
                total += path.stat().st_size
            except OSError:
                continue
            files += 1
    return {
        "files": files,
        "bytes": total,
        "average_bytes": round(total / files) if files else None,
    }


class SnapshotArchiver:
    """Saves a downscaled still per camera every ``interval_seconds``, off the capture thread."""

    def __init__(self, storage_dir: Path, settings: dict[str, Any] | None = None):
        self.storage_dir = storage_dir
        self.settings = {**DEFAULT_SNAPSHOT_SETTINGS, **(settings or {})}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="timeline-snapshots")
        self._last: dict[str, float] = {}
        self._pending = 0
        self._lock = threading.Lock()

    def update_settings(self, settings: dict[str, Any]) -> None:
        self.settings = {**DEFAULT_SNAPSHOT_SETTINGS, **settings}

    def _slot(self, wall_time: float) -> float:
        # Align to the interval grid so every camera snaps at the same wall-clock moments.
        interval = self.settings["interval_seconds"]
        return math.floor(wall_time / interval) * interval

    def is_due(self, camera_id: str, wall_time: float) -> bool:
        """Whether :meth:`maybe_capture` would take a snapshot now; lets callers skip making a frame."""
        return bool(self.settings["enabled"]) and self._last.get(camera_id) != self._slot(wall_time)

    def maybe_capture(self, camera_id: str, frame: np.ndarray, wall_time: float) -> bool:
        settings = self.settings
        if not settings["enabled"]:
            return False
        slot = self._slot(wall_time)
        if self._last.get(camera_id) == slot:
            return False
        with self._lock:
            if self._pending >= MAX_PENDING_WRITES:
                return False
            self._pending += 1
        self._last[camera_id] = slot
        height, width = frame.shape[:2]
        target_width = min(width, settings["width"])
        if target_width < width:
            frame = cv2.resize(
                frame, (target_width, max(1, round(height * target_width / width))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            frame = frame.copy()
        self.executor.submit(self._write, camera_id, frame, wall_time, settings["quality"])
        return True

    def _write(self, camera_id: str, frame: np.ndarray, wall_time: float, quality: int) -> None:
        try:
            encoded, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if not encoded:
                raise RuntimeError("JPEG encoding failed")
            path = snapshot_path(self.storage_dir, camera_id, wall_time)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(jpeg.tobytes())
            temporary.replace(path)
        except Exception:
            LOGGER.exception("Unable to save timeline snapshot camera_id=%s", camera_id)
        finally:
            with self._lock:
                self._pending -= 1

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=False)
