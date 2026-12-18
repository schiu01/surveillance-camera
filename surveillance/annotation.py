"""Draw object-detection boxes into saved clips, in the background.

Clips are first saved as a stream copy of the camera's video (see
:mod:`surveillance.segments`), which has no boxes. Each new event is stored with
``overlay_state = 'pending'``; this worker takes pending events oldest first, runs every
frame through the object detector, draws the boxes, encodes the result as H.264 (which
every browser plays) and replaces the clip. The database is the queue, so work left
unfinished at shutdown is picked up again on the next start.
"""

import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from surveillance.detection import annotate
from surveillance.segments import ffprobe_path

LOGGER = logging.getLogger(__name__)

PENDING, DONE, FAILED = "pending", "done", "failed"
# Widest annotated video; wider clips are scaled down. 0 turns the overlay off.
DEFAULT_OUTPUT_WIDTH = 2560
IDLE_CHECK_SECONDS = 30.0
# Run below the live capture loop so recordings never fall behind the cameras.
NICE_INCREMENT = 10


def output_width_from_env() -> int:
    try:
        return max(0, int(os.getenv("RECORDING_OVERLAY_WIDTH", str(DEFAULT_OUTPUT_WIDTH))))
    except ValueError:
        return DEFAULT_OUTPUT_WIDTH


@dataclass(frozen=True)
class ClipInfo:
    width: int  # as displayed, after any rotation metadata is applied
    height: int
    frame_rate: float
    has_audio: bool


def _even(value: float) -> int:
    return max(2, int(round(value / 2)) * 2)


def output_size(info: ClipInfo, max_width: int) -> tuple[int, int]:
    width = min(max_width, info.width)
    return _even(width), _even(info.height * width / info.width)


def probe_clip(ffmpeg_path: str, path: Path) -> ClipInfo:
    completed = subprocess.run(
        [
            ffprobe_path(ffmpeg_path), "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, timeout=30, check=True,
    )
    data = json.loads(completed.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise RuntimeError("The clip has no video stream.")
    width, height = int(video["width"]), int(video["height"])
    rotation = 0
    for side_data in video.get("side_data_list", []):
        if "rotation" in side_data:
            rotation = int(side_data["rotation"])
    if abs(rotation) % 180 == 90:
        width, height = height, width
    frames = int(video.get("nb_frames") or 0)
    duration = float(video.get("duration") or data.get("format", {}).get("duration") or 0)
    if frames > 1 and duration > 0:
        frame_rate = frames / duration
    else:
        numerator, _, denominator = str(video.get("avg_frame_rate", "10/1")).partition("/")
        frame_rate = float(numerator) / float(denominator or 1) if float(denominator or 1) else 10.0
    return ClipInfo(width, height, frame_rate, any(s.get("codec_type") == "audio" for s in streams))


def decode_command(ffmpeg_path: str, source: Path, size: tuple[int, int]) -> list[str]:
    return [
        ffmpeg_path, "-nostdin", "-loglevel", "error", "-i", str(source), "-map", "0:v:0",
        "-vf", f"scale={size[0]}:{size[1]}", "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
    ]


def encode_command(
    ffmpeg_path: str, source: Path, info: ClipInfo, size: tuple[int, int], destination: Path,
) -> list[str]:
    command = [
        ffmpeg_path, "-nostdin", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{size[0]}x{size[1]}",
        "-framerate", f"{info.frame_rate:.6f}", "-i", "pipe:0",
    ]
    if info.has_audio:
        command.extend(["-i", str(source), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"])
    command.extend([
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(destination),
    ])
    return command


class ClipAnnotator:
    """One background thread that adds detection boxes to pending clips."""

    def __init__(self, database: Any, detector: Any, storage_dir: Path, ffmpeg_path: str,
                 output_width: int = DEFAULT_OUTPUT_WIDTH):
        self.database = database
        self.detector = detector
        self.storage_dir = storage_dir
        self.ffmpeg_path = ffmpeg_path
        self.output_width = output_width
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._processes: list[subprocess.Popen] = []
        self._thread = threading.Thread(target=self._run, daemon=True, name="clip-annotator")
        self.processed = 0
        self.failed = 0
        self.last_error: str | None = None
        self.last_finished_at: float | None = None
        self.average_seconds_per_clip_second: float | None = None

    @property
    def enabled(self) -> bool:
        return self.output_width > 0

    def start(self) -> None:
        if self.enabled:
            self._thread.start()

    def notify(self) -> None:
        """A new clip is waiting."""
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for process in list(self._processes):
            if process.poll() is None:
                process.kill()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "output_width": self.output_width,
            "processed": self.processed,
            "failed": self.failed,
            "last_error": self.last_error,
            "last_finished_at": self.last_finished_at,
            "seconds_per_clip_second": self.average_seconds_per_clip_second,
            **self.database.overlay_counts(),
        }

    def _run(self) -> None:
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), NICE_INCREMENT)
        except OSError:
            pass
        while not self._stop.is_set():
            try:
                event = self.database.next_pending_overlay()
            except Exception:
                LOGGER.exception("Unable to read clips waiting for the box overlay.")
                event = None
            if event is None:
                self._wake.wait(IDLE_CHECK_SECONDS)
                self._wake.clear()
                continue
            self.process(event)

    def process(self, event: dict[str, Any]) -> bool:
        """Annotate one event's clip in place. Returns whether it succeeded."""
        source = self.storage_dir / event["video_path"]
        staged = source.with_name(f".{source.stem}.overlay.mp4")
        started = time.monotonic()
        try:
            info = probe_clip(self.ffmpeg_path, source)
            size = output_size(info, self.output_width)
            self._render(source, info, size, staged)
            if self._stop.is_set():
                raise InterruptedError
            if self.database.get_event(event["id"]) is None:
                return False  # deleted while it was being processed
            os.replace(staged, source)
            self.database.set_overlay_state(event["id"], DONE)
        except InterruptedError:
            return False  # stays pending; finished on the next start
        except Exception as error:
            if self._stop.is_set():
                return False
            LOGGER.exception("Box overlay failed for event %s (%s).", event["id"], source.name)
            self.failed += 1
            self.last_error = f"Event {event['id']}: {error}"
            try:
                self.database.set_overlay_state(event["id"], FAILED)
            except Exception:
                LOGGER.exception("Unable to mark event %s as failed.", event["id"])
            return False
        finally:
            staged.unlink(missing_ok=True)
        elapsed = time.monotonic() - started
        clip_seconds = max(0.1, float(event.get("duration") or 0))
        ratio = elapsed / clip_seconds
        self.average_seconds_per_clip_second = (
            ratio if self.average_seconds_per_clip_second is None
            else self.average_seconds_per_clip_second * 0.8 + ratio * 0.2
        )
        self.processed += 1
        self.last_error = None
        self.last_finished_at = time.time()
        LOGGER.info(
            "Box overlay added event_id=%s clip_seconds=%.1f processing_seconds=%.1f size=%sx%s",
            event["id"], clip_seconds, elapsed, *size,
        )
        return True

    def _render(self, source: Path, info: ClipInfo, size: tuple[int, int], destination: Path) -> None:
        width, height = size
        frame_bytes = width * height * 3
        decoder = self._spawn(
            decode_command(self.ffmpeg_path, source, size),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        )
        encoder = self._spawn(
            encode_command(self.ffmpeg_path, source, info, size, destination),
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        )
        frames = 0
        try:
            while not self._stop.is_set():
                data = _read_exact(decoder.stdout, frame_bytes)
                if len(data) < frame_bytes:
                    break
                frame = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
                detections = self.detector.detect(frame)
                output = annotate(frame, detections) if detections else frame
                encoder.stdin.write(output.tobytes())
                frames += 1
        finally:
            for stream in (encoder.stdin, decoder.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
            decoder_status = _wait(decoder)
            encoder_status = _wait(encoder)
            for process in (decoder, encoder):
                if process in self._processes:
                    self._processes.remove(process)
        if self._stop.is_set():
            raise InterruptedError
        if decoder_status != 0:
            raise RuntimeError(f"Decoding failed: {_errors(decoder)}")
        if encoder_status != 0:
            raise RuntimeError(f"Encoding failed: {_errors(encoder)}")
        if frames == 0:
            raise RuntimeError("The clip had no frames to decode.")

    def _spawn(self, command: list[str], **streams: Any) -> subprocess.Popen:
        process = subprocess.Popen(
            command, stderr=subprocess.PIPE,
            preexec_fn=lambda: os.nice(NICE_INCREMENT), **streams,
        )
        self._processes.append(process)
        return process


def _read_exact(stream: Any, length: int) -> bytes:
    data = bytearray()
    while len(data) < length:
        chunk = stream.read(length - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _wait(process: subprocess.Popen) -> int:
    try:
        return process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()


def _errors(process: subprocess.Popen) -> str:
    try:
        text = process.stderr.read().decode("utf-8", "replace").strip() if process.stderr else ""
    except (OSError, ValueError):
        text = ""
    return text[-500:] or f"FFmpeg exited with status {process.returncode}"
