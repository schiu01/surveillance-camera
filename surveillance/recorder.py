import logging
import math
import os
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np

from surveillance.audio import AudioCapture
from surveillance.config import CameraConfig, Settings
from surveillance.database import EventDatabase
from surveillance.detection import Detection
from surveillance.time_utils import server_local_date

LOGGER = logging.getLogger(__name__)
MAX_CLIP_SECONDS = 25.0
MAX_POST_DETECTION_SECONDS = 10.0
# NVIDIA's H.264 encoder rejects frames wider or taller than this, so larger clips are
# scaled down to fit (aspect ratio kept). Detection still runs at full resolution.
NVENC_H264_MAX_DIMENSION = 4096
H264_ENCODER_PREFERENCE = ("libx264", "h264_nvenc")


@dataclass(frozen=True)
class VideoEncoder:
    """An H.264 encoder together with the FFmpeg binary that provides it."""

    ffmpeg_path: str
    codec: str


def utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


@dataclass
class FrameSample:
    monotonic_time: float
    jpeg: bytes
    captured_at: str


@dataclass
class PendingClip:
    camera: CameraConfig
    detected_at: str
    started_at: str
    ended_at: str
    start_monotonic: float
    end_monotonic: float
    video_duration: float
    video_temp_path: Path
    thumbnail: bytes
    counts: dict[str, int]
    fps: float


class EventRecorder:
    def __init__(
        self,
        camera: CameraConfig,
        settings: Settings,
        database: EventDatabase,
        executor: ThreadPoolExecutor,
        audio: AudioCapture | None,
        video_encoder: "str | VideoEncoder | Sequence[VideoEncoder]",
    ):
        self.camera = camera
        self.settings = settings
        self.database = database
        self.executor = executor
        self.audio = audio
        if isinstance(video_encoder, (str, VideoEncoder)):
            video_encoder = (video_encoder,)
        self._video_encoders = tuple(video_encoder)
        if not self._video_encoders:
            raise ValueError("At least one video encoder is required.")
        # Outcome of the most recent clips, for health reporting.
        self.clips_saved = 0
        self.clips_failed = 0
        self.last_saved_at: float | None = None
        self.last_failure_at: float | None = None
        self.last_failure: str | None = None
        self.last_encoder_used: VideoEncoder | None = None
        self.writer: cv2.VideoWriter | None = None
        self.video_temp_path: Path | None = None
        self.detected_at = ""
        self.started_at = ""
        self.start_monotonic = 0.0
        self.detection_monotonic = 0.0
        self.frames_written = 0
        self.last_detected = 0.0
        self.thumbnail = b""
        self.counts = {"person": 0, "vehicle": 0, "animal": 0}
        self.frame_size: tuple[int, int] | None = None

    @property
    def active(self) -> bool:
        return self.writer is not None

    def start(self, samples: list[FrameSample], detections: list[Detection]) -> None:
        first = samples[0]
        event_id = uuid.uuid4().hex
        temp_dir = self.settings.storage_dir / ".tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        self.video_temp_path = temp_dir / f"{event_id}.mp4"
        first_frame = cv2.imdecode(np.frombuffer(first.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if first_frame is None:
            raise RuntimeError("Unable to decode the first event frame.")
        height, width = first_frame.shape[:2]
        self.frame_size = (width, height)
        self.writer = cv2.VideoWriter(
            str(self.video_temp_path), cv2.VideoWriter_fourcc(*"mp4v"),
            self.settings.capture_fps, self.frame_size,
        )
        if not self.writer.isOpened():
            self.writer = None
            raise RuntimeError(f"Unable to create event video for camera {self.camera.id!r}.")
        self.detected_at = samples[-1].captured_at
        self.started_at = first.captured_at
        self.start_monotonic = first.monotonic_time
        self.detection_monotonic = samples[-1].monotonic_time
        self.frames_written = 0
        self.last_detected = samples[-1].monotonic_time
        self.thumbnail = samples[-1].jpeg
        self._merge_counts(detections)
        for sample in samples:
            self._write(sample)

    def write(self, sample: FrameSample, detections: list[Detection]) -> None:
        if not self.active:
            return
        self._write(sample)
        if detections:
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
        if not self.active or self.video_temp_path is None:
            return
        self.writer.release()
        self.writer = None
        pending = PendingClip(
            camera=self.camera,
            detected_at=self.detected_at,
            started_at=self.started_at,
            ended_at=utc_iso(now + time.time() - time.monotonic()),
            start_monotonic=self.start_monotonic,
            end_monotonic=now,
            video_duration=self.frames_written / self.settings.capture_fps,
            video_temp_path=self.video_temp_path,
            thumbnail=self.thumbnail,
            counts=self.counts.copy(),
            fps=self.settings.capture_fps,
        )
        self.video_temp_path = None
        self.counts = {"person": 0, "vehicle": 0, "animal": 0}
        self.executor.submit(self._persist, pending)

    def abort(self) -> None:
        if self.writer is not None:
            self.writer.release()
            self.writer = None
        if self.video_temp_path is not None:
            self.video_temp_path.unlink(missing_ok=True)
            self.video_temp_path = None

    def _write(self, sample: FrameSample) -> None:
        if self.writer is None:
            return
        frame = cv2.imdecode(np.frombuffer(sample.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return
        max_frames = max(
            1,
            math.floor(
                min(MAX_CLIP_SECONDS, self.settings.event_max_seconds)
                * self.settings.capture_fps
            ),
        )
        elapsed = max(0.0, sample.monotonic_time - self.start_monotonic)
        target_frames = min(
            max_frames,
            math.floor(elapsed * self.settings.capture_fps) + 1,
        )
        for _ in range(max(0, target_frames - self.frames_written)):
            self.writer.write(frame)
            self.frames_written += 1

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
        wav_path = clip.video_temp_path.with_suffix(".wav")
        try:
            audio_bytes = self.audio.wav_bytes(clip.start_monotonic, clip.end_monotonic) if self.audio else None
            if audio_bytes:
                wav_path.write_bytes(audio_bytes)
                try:
                    self._encode(clip.video_temp_path, staged_video, wav_path)
                except (OSError, subprocess.CalledProcessError):
                    LOGGER.exception("Audio mux failed for camera %s; saving video without audio.", clip.camera.id)
                    staged_video.unlink(missing_ok=True)
                    self._encode(clip.video_temp_path, staged_video, None)
            else:
                self._encode(clip.video_temp_path, staged_video, None)
            staged_thumbnail.write_bytes(clip.thumbnail)
            os.replace(staged_video, video_path)
            os.replace(staged_thumbnail, thumbnail_path)
            event = {
                "camera_id": clip.camera.id,
                "camera_name": clip.camera.name,
                "detected_at": clip.detected_at,
                "clip_start": clip.started_at,
                "clip_end": clip.ended_at,
                "duration": round(clip.video_duration, 2),
                "video_path": str(video_path.relative_to(self.settings.storage_dir)),
                "thumbnail_path": str(thumbnail_path.relative_to(self.settings.storage_dir)),
                "persons": clip.counts["person"],
                "vehicles": clip.counts["vehicle"],
                "animals": clip.counts["animal"],
                "classes": clip.counts,
            }
            self.database.add_event(event)
            self.clips_saved += 1
            self.last_saved_at = time.time()
        except Exception as error:
            LOGGER.exception("Unable to persist event for camera %s.", clip.camera.id)
            self.clips_failed += 1
            self.last_failure_at = time.time()
            self.last_failure = (
                f"FFmpeg exited with status {error.returncode}"
                if isinstance(error, subprocess.CalledProcessError) else str(error) or type(error).__name__
            )
            video_path.unlink(missing_ok=True)
            thumbnail_path.unlink(missing_ok=True)
            staged_video.unlink(missing_ok=True)
            staged_thumbnail.unlink(missing_ok=True)
        finally:
            clip.video_temp_path.unlink(missing_ok=True)
            wav_path.unlink(missing_ok=True)

    def health(self) -> dict[str, object]:
        encoder = self.last_encoder_used
        return {
            "clips_saved": self.clips_saved,
            "clips_failed": self.clips_failed,
            "last_saved_at": self.last_saved_at,
            "last_failure_at": self.last_failure_at,
            "last_failure": self.last_failure,
            "last_encoder": f"{encoder.codec} ({encoder.ffmpeg_path})" if encoder else None,
        }

    @property
    def video_encoders(self) -> tuple[VideoEncoder, ...]:
        return tuple(
            VideoEncoder(self.settings.ffmpeg_path, encoder) if isinstance(encoder, str) else encoder
            for encoder in self._video_encoders
        )

    def _encode(self, source: Path, destination: Path, audio_path: Path | None) -> None:
        """Encode with the preferred encoder, falling back to the next one on failure.

        A hardware encoder can stop working while the service runs (for example after
        an NVIDIA driver upgrade that has not been followed by a reboot), so every
        working encoder found at startup stays available as a fallback.
        """
        last_error: subprocess.CalledProcessError | None = None
        for index, encoder in enumerate(self.video_encoders):
            if index:
                destination.unlink(missing_ok=True)
                LOGGER.warning(
                    "Retrying encode of %s with fallback encoder %s (%s).",
                    destination.name, encoder.codec, encoder.ffmpeg_path,
                )
            try:
                self._encode_with(encoder, source, destination, audio_path)
                self.last_encoder_used = encoder
                return
            except subprocess.CalledProcessError as error:
                last_error = error
        assert last_error is not None
        raise last_error

    def _encode_with(
        self, encoder: VideoEncoder, source: Path, destination: Path, audio_path: Path | None
    ) -> None:
        command = [
            encoder.ffmpeg_path, "-nostdin", "-loglevel", "error", "-y",
            "-i", str(source),
        ]
        if audio_path is not None:
            command.extend(["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0"])
        if encoder.codec == "h264_nvenc":
            limit = NVENC_H264_MAX_DIMENSION
            command.extend([
                "-vf",
                f"scale='min({limit},iw)':'min({limit},ih)'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2",
            ])
        command.extend([
            "-c:v", encoder.codec,
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ])
        if encoder.codec == "libx264":
            command.extend(["-preset", "veryfast", "-crf", "20"])
        else:
            command.extend(["-preset", "p4", "-cq", "20", "-b:v", "0"])
        if audio_path is not None:
            command.extend(["-c:a", "aac"])
        command.append(str(destination))
        try:
            subprocess.run(
                command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or b"").decode("utf-8", "replace").strip()[-800:]
            LOGGER.error(
                "FFmpeg encode failed for %s with %s: %s",
                destination.name, encoder.codec, detail or "no error output",
            )
            raise


def _ffmpeg_binaries(ffmpeg_path: str) -> list[str]:
    """The configured FFmpeg first, then any other FFmpeg on PATH as a fallback source."""
    binaries: list[str] = []
    seen: set[str] = set()
    candidates = [shutil.which(ffmpeg_path) or ffmpeg_path]
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if directory:
            candidates.append(os.path.join(directory, "ffmpeg"))
    for candidate in candidates:
        if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            continue
        key = os.path.realpath(candidate)
        if key in seen:
            continue
        seen.add(key)
        binaries.append(candidate)
    return binaries


def _encoder_works(ffmpeg_path: str, codec: str) -> bool:
    probe = subprocess.run(
        [
            ffmpeg_path, "-nostdin", "-loglevel", "error", "-f", "lavfi",
            "-i", "color=c=black:s=64x64:d=0.1", "-frames:v", "1",
            "-c:v", codec, "-f", "null", "-",
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return probe.returncode == 0


def resolve_h264_encoders(ffmpeg_path: str) -> tuple[VideoEncoder, ...]:
    """Every working H.264 encoder, in order of preference.

    The configured FFmpeg binary is preferred; other FFmpeg binaries on PATH are
    only used as fallbacks so a broken hardware encoder does not stop recording.
    """
    encoders: list[VideoEncoder] = []
    for binary in _ffmpeg_binaries(ffmpeg_path):
        try:
            available = subprocess.run(
                [binary, "-hide_banner", "-encoders"],
                check=True, capture_output=True, text=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            LOGGER.warning("Unable to list encoders for FFmpeg at %s.", binary)
            continue
        for codec in H264_ENCODER_PREFERENCE:
            if codec not in available:
                continue
            if _encoder_works(binary, codec):
                encoders.append(VideoEncoder(binary, codec))
            else:
                LOGGER.warning("H.264 encoder %s from %s failed its startup probe.", codec, binary)
    if not encoders:
        raise RuntimeError(
            "FFmpeg needs a working libx264 or h264_nvenc encoder for browser-compatible recordings."
        )
    LOGGER.info(
        "Video encoders in order of preference: %s",
        ", ".join(f"{encoder.codec} ({encoder.ffmpeg_path})" for encoder in encoders),
    )
    return tuple(encoders)


def resolve_h264_encoder(ffmpeg_path: str) -> str:
    """Backward-compatible helper returning the preferred encoder's codec name."""
    return resolve_h264_encoders(ffmpeg_path)[0].codec


class ClipFinalizer:
    def __init__(self, workers: int = 2):
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="clip-finalizer")

    def shutdown(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=False)
