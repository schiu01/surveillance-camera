"""Read camera frames from a decoder subprocess, decoded in hardware when possible.

One decoder process per camera reads the RTSP stream, drops frames down to the capture
rate *before* they reach Python, and writes two raw YUV4MPEG streams:

* ``stdout``: full-resolution frames, for live view, thumbnails, and snapshots;
* a second pipe: frames scaled to at most ``ANALYSIS_MAX_WIDTH`` wide, for motion and
  object detection.

Decoders, best first:

* :class:`GstFrameSource`: the Jetson's NVDEC through GStreamer (:mod:`surveillance.gst_decode`);
  decoding and scaling happen in hardware.
* :class:`FFmpegFrameSource` with ``use_cuda``: FFmpeg's CUDA decoders, on NVIDIA GPUs that
  have ``libnvcuvid`` (not Jetson).
* :class:`FFmpegFrameSource` on the CPU.

Frames arrive as :class:`FramePair` objects that stay in YUV until something asks for BGR,
so a frame nobody looks at costs nothing beyond reading it from the pipe.
"""

import fcntl
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO

import cv2
import numpy as np

from .rtsp_input import PrivateRtspInput, redact, rtsp_input

LOGGER = logging.getLogger(__name__)

ANALYSIS_MAX_WIDTH = 1280
RTSP_IO_TIMEOUT_MICROSECONDS = 10_000_000
# The GStreamer helper runs under the system Python, which has the python3-gi bindings.
GST_DECODE_PYTHON = os.getenv("GST_DECODE_PYTHON", "/usr/bin/python3")
GST_DECODE_SCRIPT = Path(__file__).with_name("gst_decode.py")
JPEG_QUALITY = 75


def live_frame_max_width() -> int:
    """Widest full frame the hardware decoder hands over (0: the camera's own resolution).

    The full frame feeds the live view, snapshots and thumbnails; recordings are a copy of
    the camera's stream and keep its resolution whatever this is.
    """
    try:
        return max(0, int(os.getenv("LIVE_FRAME_MAX_WIDTH", "1920")))
    except ValueError:
        return 1920
_PIPE_SIZE = 1 << 20
_F_SETPIPE_SZ = getattr(fcntl, "F_SETPIPE_SZ", 1031)
# Lines FFmpeg prints for every damaged/undecodable packet until the first keyframe; they are
# expected after (re)connecting and would otherwise hide the line that explains a failure.
_NOISE = (
    "undecodable NALU", "First slice in a frame missing", "Could not find ref with POC",
    "Error constructing the frame RPS", "Last message repeated", "Broken pipe",
    "Error muxing a packet", "Error submitting a packet", "Error writing trailer",
    "Error closing file", "Task finished with error code", "Terminating thread with return code",
    # Jetson multimedia libraries announce every decoder they open.
    "NvMMLite", "Opening in BLOCKING MODE",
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


@lru_cache(maxsize=None)
def nvdec_available() -> bool:
    """Whether the GStreamer NVDEC helper can run here (Jetson with python3-gi installed)."""
    if not sys.platform.startswith("linux") or not Path(GST_DECODE_PYTHON).exists():
        return False
    try:
        completed = subprocess.run(
            [GST_DECODE_PYTHON, "-I", str(GST_DECODE_SCRIPT), "--check"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0:
        LOGGER.info("Hardware decoding through GStreamer is unavailable: %s", completed.stderr.strip()[-300:])
    return completed.returncode == 0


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


def yuv_to_bgr(yuv: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_I420)


class FramePair:
    """One decoded frame, at full and at analysis size, converted to BGR only on request.

    The YUV data lives in the reader's buffers, which are reused: a pair is valid until the
    reader has read two more frames. The BGR arrays it returns are independent copies.
    """

    def __init__(self, full_yuv: np.ndarray, analysis_yuv: np.ndarray):
        self.full_yuv = full_yuv
        self.analysis_yuv = analysis_yuv
        self._full: np.ndarray | None = None
        self._analysis: np.ndarray | None = None

    @property
    def full_size(self) -> tuple[int, int]:
        """(width, height) of the full-resolution frame."""
        return self.full_yuv.shape[1], self.full_yuv.shape[0] * 2 // 3

    def full(self) -> np.ndarray:
        if self._full is None:
            self._full = yuv_to_bgr(self.full_yuv)
        return self._full

    def analysis(self) -> np.ndarray:
        if self._analysis is None:
            self._analysis = yuv_to_bgr(self.analysis_yuv)
        return self._analysis


class _Y4MReader:
    """Read 4:2:0 YUV4MPEG frames from a pipe, as YUV arrays in two alternating buffers."""

    def __init__(self, stream: BinaryIO):
        self.stream = stream
        header = stream.readline()
        if not header.startswith(b"YUV4MPEG2 "):
            raise FrameSourceError("The decoder ended before sending any video.")
        fields = {item[:1]: item[1:] for item in header.split()[1:]}
        try:
            self.width = int(fields[b"W"])
            self.height = int(fields[b"H"])
        except (KeyError, ValueError) as error:
            raise FrameSourceError(f"Unexpected video header from the decoder: {header[:80]!r}") from error
        colorspace = fields.get(b"C", b"420jpeg")
        if not colorspace.startswith(b"420"):
            raise FrameSourceError(f"Unexpected pixel format from the decoder: {colorspace!r}")
        self.frame_size = self.width * self.height * 3 // 2
        # Two buffers, so the previous frame stays intact while the next one is read.
        self._buffers = [bytearray(self.frame_size), bytearray(self.frame_size)]
        self._next = 0

    def read(self) -> np.ndarray | None:
        """The next frame as an I420 array of shape (height * 3 / 2, width), or None at the end."""
        marker = self.stream.readline()
        if not marker:
            return None
        if not marker.startswith(b"FRAME"):
            raise FrameSourceError("Lost frame alignment in the decoder's video stream.")
        buffer = self._buffers[self._next]
        self._next ^= 1
        view = memoryview(buffer)
        received = 0
        while received < self.frame_size:
            count = self.stream.readinto(view[received:])
            if not count:
                return None
            received += count
        return np.frombuffer(buffer, dtype=np.uint8).reshape(self.height * 3 // 2, self.width)


class _PipeFrameSource:
    """One decoding session for a camera. Use :meth:`open`, :meth:`read`, :meth:`close`."""

    stopped_message = "The decoder stopped returning frames."

    def __init__(self, url: str, fps: float):
        self.url = url
        self.fps = fps
        self.process: subprocess.Popen | None = None
        self._analysis_stream: BinaryIO | None = None
        self._full: _Y4MReader | None = None
        self._analysis: _Y4MReader | None = None
        self._errors: deque[str] = deque(maxlen=5)
        self._lock = threading.Lock()
        self._closed = False

    @property
    def decoder(self) -> str:
        raise NotImplementedError

    @property
    def resolution(self) -> tuple[int, int] | None:
        return (self._full.width, self._full.height) if self._full else None

    def _start(self, analysis_fd: int) -> subprocess.Popen:
        """Start the decoder process, writing analysis frames to ``analysis_fd``."""
        raise NotImplementedError

    def _cleanup(self) -> None:
        """Release what :meth:`_start` set up besides the process."""

    def open(self) -> None:
        """Start the decoder and wait for the stream headers (blocks until the camera answers)."""
        read_fd, write_fd = os.pipe()
        try:
            _grow_pipe(write_fd)
            with self._lock:
                if self._closed:
                    raise FrameSourceError("The frame source was closed.")
                self.process = self._start(write_fd)
        except BaseException:
            os.close(read_fd)
            self._cleanup()
            raise
        finally:
            os.close(write_fd)
        self._analysis_stream = os.fdopen(read_fd, "rb", buffering=_PIPE_SIZE)
        _grow_pipe(self.process.stdout.fileno())
        threading.Thread(
            target=self._drain_errors, args=(self.process.stderr,), daemon=True,
            name="decoder-stderr",
        ).start()
        try:
            self._full = _Y4MReader(self.process.stdout)
            self._analysis = _Y4MReader(self._analysis_stream)
        except FrameSourceError as error:
            raise FrameSourceError(self._explain(str(error))) from None

    def read(self) -> FramePair | None:
        """Return the next frame pair, or None when the stream ended."""
        if self._full is None or self._analysis is None:
            return None
        try:
            full = self._full.read()
            analysis = self._analysis.read() if full is not None else None
        except (OSError, ValueError):
            return None
        if full is None or analysis is None:
            return None
        return FramePair(full, analysis)

    def last_error(self) -> str:
        return self._explain(self.stopped_message)

    def set_jpeg(self, enabled: bool) -> None:
        """Ask for ready-made JPEGs of the full frame (only hardware decoding makes them)."""

    def latest_jpeg(self, max_age: float) -> bytes | None:
        """The newest ready-made JPEG if it is at most ``max_age`` seconds old, else None."""
        return None

    def close(self) -> None:
        """Stop the decoder; safe to call from another thread to unblock a pending read."""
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
        self._cleanup()
        for stream in (
            self._analysis_stream,
            process.stdout if process else None,
        ):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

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


class FFmpegFrameSource(_PipeFrameSource):
    """Decode with FFmpeg, on the CPU or (``use_cuda``) with FFmpeg's CUDA decoders."""

    stopped_message = "FFmpeg stopped returning frames."

    def __init__(self, ffmpeg_path: str, url: str, fps: float, use_cuda: bool):
        super().__init__(url, fps)
        self.ffmpeg_path = ffmpeg_path
        self.use_cuda = use_cuda
        self._input: PrivateRtspInput | None = None

    @property
    def decoder(self) -> str:
        return "cuda" if self.use_cuda else "cpu"

    def _start(self, analysis_fd: int) -> subprocess.Popen:
        # The URL goes in a private file so the password is not in FFmpeg's arguments.
        self._input = rtsp_input(self.url, RTSP_IO_TIMEOUT_MICROSECONDS)
        return subprocess.Popen(
            build_command(self.ffmpeg_path, self._input.args, self.fps, analysis_fd, self.use_cuda),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(analysis_fd,), bufsize=_PIPE_SIZE,
        )

    def _cleanup(self) -> None:
        with self._lock:
            private_input, self._input = self._input, None
        if private_input is not None:
            private_input.close()


class GstFrameSource(_PipeFrameSource):
    """Decode on the Jetson's NVDEC through the GStreamer helper in :mod:`surveillance.gst_decode`.

    The VIC engine scales the full frame to :func:`live_frame_max_width`, and on request
    (:meth:`set_jpeg`) the NVJPG engine encodes it as JPEG for the live view.
    """

    stopped_message = "The hardware decoder stopped returning frames."

    def __init__(self, url: str, fps: float, full_width: int | None = None):
        super().__init__(url, fps)
        self.full_width = live_frame_max_width() if full_width is None else full_width
        self._stdin: BinaryIO | None = None
        self._jpeg_on = False
        self._jpeg: tuple[float, bytes] | None = None

    @property
    def decoder(self) -> str:
        return "nvdec"

    def _start(self, analysis_fd: int) -> subprocess.Popen:
        jpeg_read, jpeg_write = os.pipe()
        try:
            _grow_pipe(jpeg_write)
            process = subprocess.Popen(
                [
                    GST_DECODE_PYTHON, "-I", str(GST_DECODE_SCRIPT), "--fps", f"{self.fps:g}",
                    "--analysis-width", str(ANALYSIS_MAX_WIDTH), "--analysis-fd", str(analysis_fd),
                    "--full-width", str(self.full_width), "--jpeg-fd", str(jpeg_write),
                    "--jpeg-quality", str(JPEG_QUALITY),
                ],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(analysis_fd, jpeg_write), bufsize=_PIPE_SIZE,
            )
        except BaseException:
            os.close(jpeg_read)
            raise
        finally:
            os.close(jpeg_write)
        threading.Thread(
            target=self._read_jpegs, args=(os.fdopen(jpeg_read, "rb", buffering=_PIPE_SIZE),),
            daemon=True, name="decoder-jpeg",
        ).start()
        # The URL goes through stdin so the password is not in the helper's arguments.
        # stdin stays open afterwards for "jpeg on" / "jpeg off". (open() holds the lock
        # while this runs, so no _send() here.)
        try:
            process.stdin.write(self.url.encode("utf-8") + b"\n")
            process.stdin.flush()
        except OSError:
            pass  # The helper already exited; open() reports why from its stderr.
        self._stdin = process.stdin
        return process

    def _send(self, line: str) -> None:
        with self._lock:
            stdin = self._stdin
            if stdin is None:
                return
            try:
                stdin.write(line.encode("utf-8"))
                stdin.flush()
            except (OSError, ValueError):
                pass  # The helper exited; read() and last_error() report why.

    def set_jpeg(self, enabled: bool) -> None:
        if enabled != self._jpeg_on:
            self._jpeg_on = enabled
            if not enabled:
                self._jpeg = None  # never hand out a stale picture when turned on again
            self._send("jpeg on\n" if enabled else "jpeg off\n")

    def latest_jpeg(self, max_age: float) -> bytes | None:
        latest = self._jpeg
        if not self._jpeg_on or latest is None or time.monotonic() - latest[0] > max_age:
            return None
        return latest[1]

    def _read_jpegs(self, stream: BinaryIO) -> None:
        try:
            while True:
                header = stream.readline()
                if not header.startswith(b"JPEG "):
                    return
                length = int(header[5:])
                data = stream.read(length)
                if len(data) != length:
                    return
                self._jpeg = (time.monotonic(), data)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def _cleanup(self) -> None:
        with self._lock:
            stdin, self._stdin = self._stdin, None
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass


def _grow_pipe(fd: int) -> None:
    try:
        fcntl.fcntl(fd, _F_SETPIPE_SZ, _PIPE_SIZE)
    except OSError:
        pass  # A smaller pipe only means more system calls.
