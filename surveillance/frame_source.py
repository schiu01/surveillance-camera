"""Read camera frames through an FFmpeg subprocess, decoded on the NVIDIA GPU when possible.

One FFmpeg process per camera decodes the RTSP stream (NVDEC when available), drops frames
down to the capture rate *before* they reach Python, and writes two raw YUV4MPEG streams:

* ``stdout``: full-resolution frames, for live view, recordings, and snapshots;
* a second pipe: frames scaled to at most ``ANALYSIS_MAX_WIDTH`` wide, for motion and
  object detection.

On the GPU path, decoding, frame-rate reduction, and scaling all happen on the GPU; only
the YUV→BGR conversion of the kept frames runs on the CPU.
"""

import fcntl
import logging
import os
import subprocess
import threading
from collections import deque
from functools import lru_cache
from typing import BinaryIO

import cv2
import numpy as np

from .rtsp_input import PrivateRtspInput, redact, rtsp_input

LOGGER = logging.getLogger(__name__)

ANALYSIS_MAX_WIDTH = 1280
RTSP_IO_TIMEOUT_MICROSECONDS = 10_000_000
_PIPE_SIZE = 1 << 20
_F_SETPIPE_SZ = getattr(fcntl, "F_SETPIPE_SZ", 1031)
# Lines FFmpeg prints for every damaged/undecodable packet until the first keyframe; they are
# expected after (re)connecting and would otherwise hide the line that explains a failure.
_NOISE = (
    "undecodable NALU", "First slice in a frame missing", "Could not find ref with POC",
    "Error constructing the frame RPS", "Last message repeated", "Broken pipe",
    "Error muxing a packet", "Error submitting a packet", "Error writing trailer",
    "Error closing file", "Task finished with error code", "Terminating thread with return code",
)


class FrameSourceError(RuntimeError):
    pass


@lru_cache(maxsize=None)
def cuda_decoding_available(ffmpeg_path: str) -> bool:
    """Whether this FFmpeg build can decode with CUDA and scale with ``scale_cuda``."""
    try:
        hwaccels = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=15,
        ).stdout
        filters = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "cuda" in hwaccels.split() and " scale_cuda " in filters


def build_command(
    ffmpeg_path: str, input_args: list[str], fps: float, analysis_fd: int, use_cuda: bool,
) -> list[str]:
    """``input_args`` opens the camera; see :func:`surveillance.rtsp_input.rtsp_input`."""
    width = f"w='min({ANALYSIS_MAX_WIDTH},iw)':h=-2"
    if use_cuda:
        graph = (
            f"[0:v]fps={fps:g},split=2[a][b];"
            "[a]scale_cuda=format=yuv420p,hwdownload,format=yuv420p[full];"
            f"[b]scale_cuda={width}:format=yuv420p,hwdownload,format=yuv420p[analysis]"
        )
        decode = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    else:
        graph = (
            f"[0:v]fps={fps:g},format=yuv420p,split=2[full][b];"
            f"[b]scale={width}[analysis]"
        )
        decode = []
    return [
        ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel", "error",
        *decode, *input_args, "-an", "-sn", "-dn",
        "-filter_complex", graph,
        "-map", "[full]", "-f", "yuv4mpegpipe", "pipe:1",
        "-map", "[analysis]", "-f", "yuv4mpegpipe", f"pipe:{analysis_fd}",
    ]


class _Y4MReader:
    """Read 4:2:0 YUV4MPEG frames from a pipe and convert them to BGR."""

    def __init__(self, stream: BinaryIO):
        self.stream = stream
        header = stream.readline()
        if not header.startswith(b"YUV4MPEG2 "):
            raise FrameSourceError("FFmpeg ended before sending any video.")
        fields = {item[:1]: item[1:] for item in header.split()[1:]}
        try:
            self.width = int(fields[b"W"])
            self.height = int(fields[b"H"])
        except (KeyError, ValueError) as error:
            raise FrameSourceError(f"Unexpected video header from FFmpeg: {header[:80]!r}") from error
        colorspace = fields.get(b"C", b"420jpeg")
        if not colorspace.startswith(b"420"):
            raise FrameSourceError(f"Unexpected pixel format from FFmpeg: {colorspace!r}")
        self.frame_size = self.width * self.height * 3 // 2
        self._buffer = bytearray(self.frame_size)
        self._view = memoryview(self._buffer)

    def read(self) -> np.ndarray | None:
        marker = self.stream.readline()
        if not marker:
            return None
        if not marker.startswith(b"FRAME"):
            raise FrameSourceError("Lost frame alignment in the FFmpeg video stream.")
        received = 0
        while received < self.frame_size:
            count = self.stream.readinto(self._view[received:])
            if not count:
                return None
            received += count
        yuv = np.frombuffer(self._buffer, dtype=np.uint8).reshape(self.height * 3 // 2, self.width)
        return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)


class FFmpegFrameSource:
    """One FFmpeg decoding session for a camera. Use :meth:`open`, :meth:`read`, :meth:`close`."""

    def __init__(self, ffmpeg_path: str, url: str, fps: float, use_cuda: bool):
        self.ffmpeg_path = ffmpeg_path
        self.url = url
        self.fps = fps
        self.use_cuda = use_cuda
        self.process: subprocess.Popen | None = None
        self._input: PrivateRtspInput | None = None
        self._analysis_stream: BinaryIO | None = None
        self._full: _Y4MReader | None = None
        self._analysis: _Y4MReader | None = None
        self._errors: deque[str] = deque(maxlen=5)
        self._lock = threading.Lock()
        self._closed = False

    @property
    def decoder(self) -> str:
        return "cuda" if self.use_cuda else "cpu"

    @property
    def resolution(self) -> tuple[int, int] | None:
        return (self._full.width, self._full.height) if self._full else None

    def open(self) -> None:
        """Start FFmpeg and wait for the stream headers (blocks until the camera answers)."""
        read_fd, write_fd = os.pipe()
        try:
            _grow_pipe(write_fd)
            with self._lock:
                if self._closed:
                    raise FrameSourceError("The frame source was closed.")
                # The URL goes in a private file so the password is not in FFmpeg's arguments.
                self._input = rtsp_input(self.url, RTSP_IO_TIMEOUT_MICROSECONDS)
                self.process = subprocess.Popen(
                    build_command(self.ffmpeg_path, self._input.args, self.fps, write_fd, self.use_cuda),
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    pass_fds=(write_fd,), bufsize=_PIPE_SIZE,
                )
        except BaseException:
            os.close(read_fd)
            self._remove_input()
            raise
        finally:
            os.close(write_fd)
        self._analysis_stream = os.fdopen(read_fd, "rb", buffering=_PIPE_SIZE)
        _grow_pipe(self.process.stdout.fileno())
        threading.Thread(
            target=self._drain_errors, args=(self.process.stderr,), daemon=True,
            name="ffmpeg-stderr",
        ).start()
        try:
            self._full = _Y4MReader(self.process.stdout)
            self._analysis = _Y4MReader(self._analysis_stream)
        except FrameSourceError as error:
            raise FrameSourceError(self._explain(str(error))) from None

    def read(self) -> tuple[np.ndarray, np.ndarray] | None:
        """Return the next (full, analysis) frame pair, or None when the stream ended."""
        if self._full is None or self._analysis is None:
            return None
        try:
            full = self._full.read()
            analysis = self._analysis.read() if full is not None else None
        except (OSError, ValueError):
            return None
        if full is None or analysis is None:
            return None
        return full, analysis

    def last_error(self) -> str:
        return self._explain("FFmpeg stopped returning frames.")

    def close(self) -> None:
        """Stop FFmpeg; safe to call from another thread to unblock a pending read."""
        with self._lock:
            self._closed = True
            process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)
        self._remove_input()
        for stream in (
            self._analysis_stream,
            process.stdout if process else None,
        ):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

    def _remove_input(self) -> None:
        with self._lock:
            private_input, self._input = self._input, None
        if private_input is not None:
            private_input.close()

    def _explain(self, message: str) -> str:
        detail = self._errors[-1] if self._errors else ""
        return f"{message} {detail}".strip() if detail else message

    def _drain_errors(self, stream: BinaryIO) -> None:
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if line and not any(noise in line for noise in _NOISE):
                    # Never keep the URL: it carries the camera's credentials.
                    line = redact(line, self.url)
                    self._errors.append(line[:300])
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _grow_pipe(fd: int) -> None:
    try:
        fcntl.fcntl(fd, _F_SETPIPE_SZ, _PIPE_SIZE)
    except OSError:
        pass  # A smaller pipe only means more system calls.
