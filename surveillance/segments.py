"""Keep a rolling buffer of the camera's own video and cut event clips from it.

A background FFmpeg copies the camera's RTSP stream, without decoding or re-encoding it,
into short MPEG-TS segments that each start on a keyframe. An event clip is made by
joining the segments that cover the event into an MP4, again without re-encoding, so
recordings play at the camera's own frame rate and cost almost no CPU.

Segments are timed on this process's monotonic clock by noting when each segment file
appears (FFmpeg creates it when the segment's first keyframe arrives), which is the
same clock the capture loop stamps detection frames with.
"""

import logging
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .rtsp_input import redact as _redact
from .rtsp_input import rtsp_input

LOGGER = logging.getLogger(__name__)

SEGMENT_SECONDS = 2
# Segments older than this are deleted; it must cover the longest clip plus pre-roll,
# plus a keyframe interval and the time a queued clip can wait for a finalizer thread.
RETENTION_SECONDS = 120.0
POLL_SECONDS = 0.2
RESTART_DELAY_SECONDS = 5.0
RTSP_IO_TIMEOUT_MICROSECONDS = 10_000_000
# Wait this long past a clip's end before reading it, so FFmpeg has written that video.
CLIP_SETTLE_SECONDS = 1.0
# Keyframes further apart than this make clips start well before the event.
LONG_KEYFRAME_INTERVAL_SECONDS = 4.0
_ANNEXB_FILTERS = {"h264": "h264_mp4toannexb", "hevc": "hevc_mp4toannexb"}


class ClipUnavailableError(RuntimeError):
    """The buffer holds no video for the requested time."""


@dataclass(frozen=True)
class StreamInfo:
    video_codec: str
    width: int | None
    height: int | None
    audio_codec: str | None


@dataclass
class Segment:
    path: Path
    start: float  # monotonic time its first keyframe arrived
    end: float | None = None  # start of the next segment; None while still being written
    # The first segment after connecting starts before the camera's first keyframe and
    # holds little decodable video, so clips never use it.
    usable: bool = True


def ffprobe_path(ffmpeg_path: str) -> str:
    """The ffprobe that ships beside the configured ffmpeg, else the one on PATH."""
    resolved = shutil.which(ffmpeg_path) or ffmpeg_path
    sibling = Path(resolved).with_name("ffprobe")
    return str(sibling) if sibling.is_file() else "ffprobe"


def probe_stream(ffmpeg_path: str, url: str, timeout: float = 30.0) -> StreamInfo:
    # The URL goes in a private file so the password is not in ffprobe's arguments.
    with rtsp_input(url, RTSP_IO_TIMEOUT_MICROSECONDS) as camera:
        completed = subprocess.run(
            [
                ffprobe_path(ffmpeg_path), "-v", "error", *camera.args,
                "-show_entries", "stream=codec_type,codec_name,width,height", "-of", "compact=p=0",
            ],
            capture_output=True, text=True, timeout=timeout,
        )
    video = audio = None
    for line in completed.stdout.splitlines():
        fields = dict(item.split("=", 1) for item in line.split("|") if "=" in item)
        if fields.get("codec_type") == "video" and video is None:
            video = fields
        elif fields.get("codec_type") == "audio" and audio is None:
            audio = fields
    if video is None:
        detail = _redact(completed.stderr.strip().splitlines()[-1] if completed.stderr.strip() else "", url)
        raise RuntimeError(f"Unable to read the camera's video stream. {detail}".strip())

    def number(value: str | None) -> int | None:
        return int(value) if value and value.isdigit() else None

    return StreamInfo(
        video_codec=video.get("codec_name", "unknown"),
        width=number(video.get("width")),
        height=number(video.get("height")),
        audio_codec=audio.get("codec_name") if audio else None,
    )


def build_segment_command(
    ffmpeg_path: str, input_args: list[str], info: StreamInfo, include_audio: bool, pattern: Path,
) -> list[str]:
    """``input_args`` opens the camera; see :func:`surveillance.rtsp_input.rtsp_input`."""
    command = [
        ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel", "error",
        *input_args, "-map", "0:v:0",
    ]
    if include_audio and info.audio_codec:
        command.extend(["-map", "0:a:0"])
    command.extend(["-c", "copy"])
    # The segment muxer does not add these itself, and MPEG-TS needs Annex B video.
    if info.video_codec in _ANNEXB_FILTERS:
        command.extend(["-bsf:v", _ANNEXB_FILTERS[info.video_codec]])
    command.extend([
        "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-segment_format", "mpegts",
        "-reset_timestamps", "0", str(pattern),
    ])
    return command


def build_clip_command(
    ffmpeg_path: str, concat_list: Path, duration: float, info: StreamInfo,
    include_audio: bool, rotation: int, destination: Path,
) -> list[str]:
    command = [ffmpeg_path, "-nostdin", "-loglevel", "error", "-y"]
    if rotation:
        # The capture setting turns the picture clockwise; this option counts the other way.
        command.extend(["-display_rotation:v", str(-rotation)])
    command.extend(["-f", "concat", "-safe", "0", "-i", str(concat_list), "-map", "0:v:0"])
    if include_audio and info.audio_codec:
        command.extend(["-map", "0:a:0", "-c:a", "copy" if info.audio_codec == "aac" else "aac"])
    command.extend(["-c:v", "copy"])
    if info.video_codec == "hevc":
        command.extend(["-tag:v", "hvc1"])  # what Safari and Chrome expect for HEVC in MP4
    command.extend(["-t", f"{duration:.3f}", "-movflags", "+faststart", str(destination)])
    return command


class SegmentBuffer:
    """One camera's rolling buffer of stream-copied segments."""

    def __init__(self, camera_id: str, url: str, ffmpeg_path: str, directory: Path, include_audio: bool):
        self.camera_id = camera_id
        self.url = url
        self.ffmpeg_path = ffmpeg_path
        self.directory = directory
        self.include_audio = include_audio
        self.info: StreamInfo | None = None
        self._segments: list[Segment] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._enabled = threading.Event()
        self._enabled.set()
        self._process: subprocess.Popen | None = None
        self._errors: deque[str] = deque(maxlen=5)
        self._session = 0
        self.restarts = 0
        self.last_error: str | None = None
        self.last_segment_at: float | None = None
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"segments-{camera_id}")

    # Lifecycle -------------------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._enabled.set()  # wake a disabled loop so it can exit
        self._terminate()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
        # The files stay until the next start, so clips still being saved can use them.

    def set_enabled(self, enabled: bool) -> None:
        """Run FFmpeg only while clips can be recorded (it holds an RTSP session)."""
        if enabled == self._enabled.is_set():
            return
        if enabled:
            self._enabled.set()
        else:
            self._enabled.clear()
            self._terminate()

    @property
    def enabled(self) -> bool:
        return self._enabled.is_set()

    @property
    def running(self) -> bool:
        process = self._process
        return process is not None and process.poll() is None

    def _terminate(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()

    def _run(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
        self.directory.mkdir(parents=True, exist_ok=True)
        while not self._stop.is_set():
            if not self._enabled.is_set():
                self._enabled.wait()
                continue
            try:
                self._run_session()
            except Exception as error:  # keep the buffer alive whatever one session hit
                LOGGER.exception("Segment recording failed camera_id=%s", self.camera_id)
                self.last_error = str(error)
            if not self._stop.is_set() and self._enabled.is_set():
                self.restarts += 1
                self._stop.wait(RESTART_DELAY_SECONDS)

    def _run_session(self) -> None:
        if self.info is None:
            try:
                self.info = probe_stream(self.ffmpeg_path, self.url)
            except (OSError, subprocess.TimeoutExpired, RuntimeError) as error:
                self.last_error = _redact(str(error), self.url)
                LOGGER.warning("Unable to probe camera stream camera_id=%s: %s", self.camera_id, self.last_error)
                return
            LOGGER.info(
                "Recording by stream copy camera_id=%s video=%s %sx%s audio=%s",
                self.camera_id, self.info.video_codec, self.info.width, self.info.height,
                self.info.audio_codec if self.include_audio else "off",
            )
        self._session += 1
        prefix = f"s{self._session:04d}_"
        # The URL goes in a private file so the password is not in FFmpeg's arguments.
        with rtsp_input(self.url, RTSP_IO_TIMEOUT_MICROSECONDS) as camera:
            command = build_segment_command(
                self.ffmpeg_path, camera.args, self.info, self.include_audio,
                self.directory / f"{prefix}%06d.ts",
            )
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            self._watch_session(process, prefix)

    def _watch_session(self, process: subprocess.Popen, prefix: str) -> None:
        self._process = process
        threading.Thread(target=self._drain_errors, args=(process,), daemon=True).start()
        seen: set[str] = set()
        try:
            while not self._stop.is_set() and process.poll() is None:
                self._discover(prefix, seen)
                self._prune()
                self._stop.wait(POLL_SECONDS)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            self._process = None
            with self._lock:
                if self._segments and self._segments[-1].end is None:
                    self._segments[-1].end = time.monotonic()
        if not self._stop.is_set() and self._enabled.is_set():
            detail = self._errors[-1] if self._errors else f"FFmpeg exited with status {process.returncode}"
            self.last_error = detail
            LOGGER.warning("Segment recording stopped camera_id=%s: %s", self.camera_id, detail)
            # The camera may have been reconfigured (for example, a new codec): probe again.
            self.info = None

    def _drain_errors(self, process: subprocess.Popen) -> None:
        try:
            for raw in iter(process.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._errors.append(_redact(line, self.url)[:300])
        except (OSError, ValueError):
            pass

    def _discover(self, prefix: str, seen: set[str]) -> None:
        now = time.monotonic()
        new = sorted(
            entry.name for entry in self.directory.iterdir()
            if entry.name.startswith(prefix) and entry.name not in seen
        )
        if not new:
            return
        with self._lock:
            for name in new:
                seen.add(name)
                if self._segments and self._segments[-1].end is None:
                    self._segments[-1].end = now
                first_of_session = not any(seen_name != name for seen_name in seen)
                self._segments.append(Segment(self.directory / name, now, usable=not first_of_session))
        self.last_segment_at = time.time()
        self.last_error = None

    def _prune(self) -> None:
        cutoff = time.monotonic() - RETENTION_SECONDS
        with self._lock:
            while len(self._segments) > 1 and (self._segments[0].end or 0) < cutoff:
                self._segments.pop(0).path.unlink(missing_ok=True)

    # Clips -----------------------------------------------------------------------------

    def keyframe_interval(self) -> float | None:
        """Typical time between keyframes, from the lengths of recent finished segments."""
        with self._lock:
            lengths = sorted(
                s.end - s.start for s in self._segments[-15:] if s.end is not None and s.usable
            )
        return lengths[len(lengths) // 2] if lengths else None

    def write_clip(
        self, start: float, end: float, destination: Path, rotation: int = 0,
    ) -> tuple[float, float]:
        """Write the video from ``start`` to ``end`` (monotonic) as an MP4.

        The clip begins at the keyframe at or before ``start``. Returns the monotonic
        times the written video actually covers.
        """
        wait = end + CLIP_SETTLE_SECONDS - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        info = self.info
        with self._lock:
            chosen = [
                Segment(s.path, s.start, s.end) for s in self._segments
                if s.usable and s.start < end and (s.end is None or s.end > start) and s.path.exists()
            ]
        if info is None or not chosen:
            raise ClipUnavailableError(
                f"No buffered video for camera {self.camera_id!r} at that time"
                + (f" ({self.last_error})" if self.last_error else "") + "."
            )
        clip_start = chosen[0].start
        available_end = chosen[-1].end or time.monotonic()
        clip_end = min(end, available_end)
        concat_list = destination.with_name(f".{destination.stem}.segments.txt")
        concat_list.write_text(
            "".join(f"file '{segment.path.as_posix()}'\n" for segment in chosen), encoding="utf-8",
        )
        command = build_clip_command(
            self.ffmpeg_path, concat_list, clip_end - clip_start, info,
            self.include_audio, rotation, destination,
        )
        try:
            subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or b"").decode("utf-8", "replace").strip()[-800:]
            LOGGER.error("Clip assembly failed for %s: %s", destination.name, detail or "no error output")
            raise
        finally:
            concat_list.unlink(missing_ok=True)
        return clip_start, clip_end

    def status(self) -> dict[str, object]:
        info = self.info
        return {
            "enabled": self.enabled,
            "running": self.running,
            "video_codec": info.video_codec if info else None,
            "width": info.width if info else None,
            "height": info.height if info else None,
            "audio_codec": (info.audio_codec if info and self.include_audio else None),
            "keyframe_interval": self.keyframe_interval(),
            "last_segment_at": self.last_segment_at,
            "last_error": self.last_error,
            "restarts": self.restarts,
        }
