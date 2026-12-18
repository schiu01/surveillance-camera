"""Per-camera capture settings: image rotation and recording/motion schedules."""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import cv2
import numpy as np

from surveillance import gpu_frames

ROTATIONS = (0, 90, 180, 270)
MAX_STRAIGHTEN_DEGREES = 45.0
# always: on all the time; off: never; active_during: on only inside the windows;
# inactive_during: on except inside the windows.
SCHEDULE_MODES = ("always", "off", "active_during", "inactive_during")
MAX_WINDOWS = 24
_TIME_PATTERN = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


@dataclass(frozen=True)
class TimeWindow:
    """A daily time range on selected weekdays (0 = Monday).

    A window whose end is earlier than its start runs overnight; the weekday refers to the
    day the window starts. A window whose start equals its end covers the whole day.
    """

    start_minute: int
    end_minute: int
    days: frozenset[int]

    def contains(self, moment: datetime) -> bool:
        minute = moment.hour * 60 + moment.minute
        today = moment.weekday()
        if self.start_minute == self.end_minute:
            return today in self.days
        if self.start_minute < self.end_minute:
            return today in self.days and self.start_minute <= minute < self.end_minute
        yesterday = (moment - timedelta(days=1)).weekday()
        return (
            (today in self.days and minute >= self.start_minute)
            or (yesterday in self.days and minute < self.end_minute)
        )


@dataclass(frozen=True)
class ActivitySchedule:
    mode: str = "always"
    windows: tuple[TimeWindow, ...] = ()

    def is_active(self, moment: datetime | None = None) -> bool:
        if self.mode == "always":
            return True
        if self.mode == "off":
            return False
        moment = moment or datetime.now().astimezone()
        inside = any(window.contains(moment) for window in self.windows)
        return inside if self.mode == "active_during" else not inside


@dataclass(frozen=True)
class CameraCaptureSettings:
    rotation: int = 0
    straighten: float = 0.0
    recording: ActivitySchedule = field(default_factory=ActivitySchedule)
    motion: ActivitySchedule = field(default_factory=ActivitySchedule)

    @classmethod
    def from_dict(cls, values: dict | None) -> "CameraCaptureSettings":
        """Build settings from stored (already validated) values, falling back to defaults."""
        values = values or {}
        try:
            return cls(
                rotation=int(values.get("rotation", 0)),
                straighten=float(values.get("straighten", 0.0)),
                recording=_schedule_from_dict(values.get("recording")),
                motion=_schedule_from_dict(values.get("motion")),
            )
        except (TypeError, ValueError, KeyError):
            return cls()

    @property
    def transforms_image(self) -> bool:
        return self.rotation != 0 or self.straighten != 0


def _schedule_from_dict(values: dict | None) -> ActivitySchedule:
    if not values:
        return ActivitySchedule()
    return ActivitySchedule(
        mode=values.get("mode", "always"),
        windows=tuple(
            TimeWindow(
                _parse_time(window["start"]),
                _parse_time(window["end"]),
                frozenset(int(day) for day in window["days"]),
            )
            for window in values.get("windows", [])
        ),
    )


def _parse_time(value: str) -> int:
    match = _TIME_PATTERN.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Times must use 24-hour HH:MM format.")
    return int(match.group(1)) * 60 + int(match.group(2))


def default_capture_settings() -> dict:
    return {
        "rotation": 0,
        "straighten": 0.0,
        "recording": {"mode": "always", "windows": []},
        "motion": {"mode": "always", "windows": []},
    }


def _validate_schedule(payload: object, label: str) -> dict:
    if payload is None:
        return {"mode": "always", "windows": []}
    if not isinstance(payload, dict):
        raise ValueError(f"{label} schedule must be an object.")
    mode = payload.get("mode", "always")
    if mode not in SCHEDULE_MODES:
        raise ValueError(f"{label} mode must be one of: {', '.join(SCHEDULE_MODES)}.")
    windows = payload.get("windows", [])
    if not isinstance(windows, list) or len(windows) > MAX_WINDOWS:
        raise ValueError(f"{label} schedule may contain up to {MAX_WINDOWS} time windows.")
    validated = []
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError(f"Each {label.lower()} time window must be an object.")
        start, end = window.get("start"), window.get("end")
        _parse_time(start)
        _parse_time(end)
        days = window.get("days")
        if (
            not isinstance(days, list) or not days
            or any(isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6 for day in days)
        ):
            raise ValueError(f"Each {label.lower()} time window needs at least one weekday (0–6).")
        validated.append({"start": start, "end": end, "days": sorted(set(days))})
    if mode in ("active_during", "inactive_during") and not validated:
        raise ValueError(f"{label} schedule needs at least one time window for the selected mode.")
    return {"mode": mode, "windows": validated}


def validate_capture_settings(payload: object) -> dict:
    """Validate browser-submitted capture settings and return their normalized form."""
    if payload is None:
        return default_capture_settings()
    if not isinstance(payload, dict):
        raise ValueError("Camera capture settings must be an object.")
    rotation = payload.get("rotation", 0)
    if isinstance(rotation, bool) or rotation not in ROTATIONS:
        raise ValueError("Rotation must be 0, 90, 180, or 270 degrees.")
    straighten = payload.get("straighten", 0.0)
    if isinstance(straighten, bool) or not isinstance(straighten, (int, float)):
        raise ValueError("Straighten angle must be a number.")
    straighten = float(straighten)
    if not math.isfinite(straighten) or abs(straighten) > MAX_STRAIGHTEN_DEGREES:
        raise ValueError(f"Straighten angle must be between -{MAX_STRAIGHTEN_DEGREES:g} and {MAX_STRAIGHTEN_DEGREES:g} degrees.")
    return {
        "rotation": int(rotation),
        "straighten": round(straighten, 1),
        "recording": _validate_schedule(payload.get("recording"), "Recording"),
        "motion": _validate_schedule(payload.get("motion"), "Motion detection"),
    }


_ROTATE_CODES = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


class FrameTransformer:
    """Apply a camera's rotation and straighten angle, caching the warp matrix."""

    def __init__(self, use_gpu: bool = False) -> None:
        self._matrix_key: tuple | None = None
        self._matrix: np.ndarray | None = None
        # Warp on the GPU when available (see surveillance.gpu_frames); for full-size frames.
        self.use_gpu = use_gpu

    def apply(self, frame: np.ndarray, settings: CameraCaptureSettings) -> np.ndarray:
        if settings.rotation:
            frame = cv2.rotate(frame, _ROTATE_CODES[settings.rotation])
        if settings.straighten:
            height, width = frame.shape[:2]
            key = (width, height, settings.straighten)
            if key != self._matrix_key:
                self._matrix = straighten_matrix(width, height, settings.straighten)
                self._matrix_key = key
            warped = gpu_frames.warp_affine(frame, self._matrix) if self.use_gpu else None
            frame = warped if warped is not None else cv2.warpAffine(
                frame, self._matrix, (width, height),
                flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0),
            )
        return frame


def straighten_matrix(width: int, height: int, degrees: float) -> np.ndarray:
    """Rotate counter-clockwise by ``degrees`` around the centre at the original scale (no zoom).

    The frame keeps its size and aspect ratio; the small corner gaps the rotation leaves are
    filled with black.
    """
    return cv2.getRotationMatrix2D((width / 2, height / 2), degrees, 1.0)


PREVIEW_MAX_WIDTH = 960


def orientation_preview(frame: np.ndarray, settings: CameraCaptureSettings) -> bytes:
    """Render a downscaled JPEG of ``frame`` with the given orientation applied."""
    height, width = frame.shape[:2]
    if width > PREVIEW_MAX_WIDTH:
        frame = cv2.resize(
            frame, (PREVIEW_MAX_WIDTH, max(1, round(height * PREVIEW_MAX_WIDTH / width))),
            interpolation=cv2.INTER_AREA,
        )
    if settings.transforms_image:
        frame = FrameTransformer().apply(frame, settings)
    encoded, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not encoded:
        raise RuntimeError("Unable to encode the orientation preview.")
    return jpeg.tobytes()
