import logging
import os
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from surveillance.config import CameraConfig, Settings
from surveillance.database import EventDatabase
from surveillance.detection import Detection
from surveillance.segments import SegmentBuffer
from surveillance.time_utils import server_local_date

LOGGER = logging.getLogger(__name__)
MAX_CLIP_SECONDS = 25.0
MAX_POST_DETECTION_SECONDS = 10.0


def utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def wall_time(monotonic_time: float) -> float:
    return monotonic_time + time.time() - time.monotonic()


@dataclass
class FrameSample:
    monotonic_time: float
    # The live picture, if one was made for this frame; the frame that starts a clip always
    # gets one, for the clip's thumbnail.
    jpeg: bytes | None
    captured_at: str


@dataclass
class PendingClip:
    camera: CameraConfig
    detected_at: str
    start_monotonic: float
    end_monotonic: float
    thumbnail: bytes
    counts: dict[str, int]
    rotation: int


class EventRecorder:
    """Decide when an event clip starts and ends; the video comes from the segment buffer.

    Clips are cut from the camera's own stream (see :mod:`surveillance.segments`), so
    nothing here touches video frames: the capture loop only reports detections.
    """

    def __init__(
        self,
        camera: CameraConfig,
        settings: Settings,
        database: EventDatabase,
        executor: ThreadPoolExecutor,
        segments: SegmentBuffer,
        on_clip_saved: Callable[[], None] | None = None,
    ):
        self.camera = camera
        self.settings = settings
        self.database = database
        self.executor = executor
        self.segments = segments
        # Called after each saved clip; when set, the clip waits for its detection boxes.
        self.on_clip_saved = on_clip_saved
        # Clockwise rotation from the capture settings, stored in the clip as display metadata.
        self.rotation = 0
        # Outcome of the most recent clips, for health reporting.
        self.clips_saved = 0
        self.clips_failed = 0
        self.last_saved_at: float | None = None
        self.last_failure_at: float | None = None
        self.last_failure: str | None = None
        self._active = False
        self.detected_at = ""
        self.start_monotonic = 0.0
        self.detection_monotonic = 0.0
        self.last_detected = 0.0
        self.thumbnail = b""
        self.counts = {"person": 0, "vehicle": 0, "animal": 0}

    @property
    def active(self) -> bool:
        return self._active

    def start(self, samples: list[FrameSample], detections: list[Detection]) -> None:
        """Open a clip whose pre-roll begins at the first buffered sample."""
        self._active = True
        self.detected_at = samples[-1].captured_at
        self.start_monotonic = samples[0].monotonic_time
        self.detection_monotonic = samples[-1].monotonic_time
        self.last_detected = samples[-1].monotonic_time
        self.thumbnail = samples[-1].jpeg
        self.counts = {"person": 0, "vehicle": 0, "animal": 0}
        self._merge_counts(detections)

    def write(self, sample: FrameSample, detections: list[Detection]) -> None:
        if self.active and detections:
            self.last_detected = sample.monotonic_time
            self._merge_counts(detections)

    def should_finish(self, now: float) -> bool:
        return self.active and (
            now - self.start_monotonic
            >= min(MAX_CLIP_SECONDS, self.settings.event_max_seconds)
            or now - self.detection_monotonic >= MAX_POST_DETECTION_SECONDS
            or now - self.last_detected >= self.settings.event_absence_seconds
        )

    def finish(self, now: float) -> None:
        if not self.active:
            return
        self._active = False
        end = min(now, self.start_monotonic + min(MAX_CLIP_SECONDS, self.settings.event_max_seconds))
        pending = PendingClip(
            camera=self.camera,
            detected_at=self.detected_at,
            start_monotonic=self.start_monotonic,
            end_monotonic=end,
            thumbnail=self.thumbnail,
            counts=self.counts.copy(),
            rotation=self.rotation,
        )
        self.counts = {"person": 0, "vehicle": 0, "animal": 0}
        self.executor.submit(self._persist, pending)

    def abort(self) -> None:
        self._active = False

    def _merge_counts(self, detections: list[Detection]) -> None:
        current = {"person": 0, "vehicle": 0, "animal": 0}
        for detection in detections:
            current[detection.category] += 1
        for category, count in current.items():
            self.counts[category] = max(self.counts[category], count)

    def _persist(self, clip: PendingClip) -> None:
        event_dir = self.settings.storage_dir / clip.camera.id / server_local_date(
            clip.detected_at
        )
        event_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{clip.detected_at.replace(':', '').replace('+', '_').replace('-', '')}_{uuid.uuid4().hex[:8]}"
        video_path = event_dir / f"{stem}.mp4"
        thumbnail_path = event_dir / f"{stem}.jpg"
        staged_video = event_dir / f".{stem}.staging.mp4"
        staged_thumbnail = event_dir / f".{stem}.staging.jpg"
        try:
            video_start, video_end = self.segments.write_clip(
                clip.start_monotonic, clip.end_monotonic, staged_video, clip.rotation,
            )
            staged_thumbnail.write_bytes(clip.thumbnail)
            os.replace(staged_video, video_path)
            os.replace(staged_thumbnail, thumbnail_path)
            event = {
                "camera_id": clip.camera.id,
                "camera_name": clip.camera.name,
                "detected_at": clip.detected_at,
                "clip_start": utc_iso(wall_time(video_start)),
                "clip_end": utc_iso(wall_time(video_end)),
                "duration": round(video_end - video_start, 2),
                "video_path": str(video_path.relative_to(self.settings.storage_dir)),
                "thumbnail_path": str(thumbnail_path.relative_to(self.settings.storage_dir)),
                "persons": clip.counts["person"],
                "vehicles": clip.counts["vehicle"],
                "animals": clip.counts["animal"],
                "classes": clip.counts,
                "overlay_state": "pending" if self.on_clip_saved else "done",
            }
            self.database.add_event(event)
            self.clips_saved += 1
            self.last_saved_at = time.time()
            if self.on_clip_saved:
                self.on_clip_saved()
        except Exception as error:
            LOGGER.exception("Unable to persist event for camera %s.", clip.camera.id)
            self.clips_failed += 1
            self.last_failure_at = time.time()
            returncode = getattr(error, "returncode", None)
            self.last_failure = (
                f"FFmpeg exited with status {returncode}" if returncode is not None
                else str(error) or type(error).__name__
            )
            video_path.unlink(missing_ok=True)
            thumbnail_path.unlink(missing_ok=True)
            staged_video.unlink(missing_ok=True)
            staged_thumbnail.unlink(missing_ok=True)

    def health(self) -> dict[str, object]:
        return {
            "clips_saved": self.clips_saved,
            "clips_failed": self.clips_failed,
            "last_saved_at": self.last_saved_at,
            "last_failure_at": self.last_failure_at,
            "last_failure": self.last_failure,
        }


class ClipFinalizer:
    def __init__(self, workers: int = 2):
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="clip-finalizer")

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=False)
