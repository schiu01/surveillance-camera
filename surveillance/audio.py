import io
import logging
import subprocess
import threading
import time
import wave
from collections import deque

LOGGER = logging.getLogger(__name__)
SAMPLE_RATE = 16000
CHANNEL_BYTES_PER_SECOND = SAMPLE_RATE * 2
CHUNK_BYTES = CHANNEL_BYTES_PER_SECOND // 10


class AudioCapture:
    """Keep a short timestamped PCM ring buffer from the camera's RTSP audio stream."""

    def __init__(self, rtsp_url: str, ffmpeg_path: str):
        self.rtsp_url = rtsp_url
        self.ffmpeg_path = ffmpeg_path
        self.chunks: deque[tuple[float, bytes]] = deque()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.process: subprocess.Popen | None = None
        self.process_lock = threading.Lock()
        self.thread = threading.Thread(target=self._read_audio, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self.process_lock:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
        if self.thread.is_alive():
            self.thread.join(timeout=3)
        if self.thread.is_alive():
            with self.process_lock:
                if self.process is not None and self.process.poll() is None:
                    self.process.kill()
            self.thread.join(timeout=2)

    def _read_audio(self) -> None:
        command = [
            self.ffmpeg_path, "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
            "-i", self.rtsp_url, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-f", "s16le", "pipe:1",
        ]
        process = None
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
            )
            with self.process_lock:
                self.process = process
            while not self.stop_event.is_set() and process.stdout is not None:
                data = self._read_exact(process.stdout, CHUNK_BYTES)
                if not data:
                    break
                started = time.monotonic() - len(data) / CHANNEL_BYTES_PER_SECOND
                with self.lock:
                    self.chunks.append((started, data))
                    while self.chunks and started - self.chunks[0][0] > 16:
                        self.chunks.popleft()
        except OSError:
            LOGGER.exception("Unable to start FFmpeg audio capture.")
        finally:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    @staticmethod
    def _read_exact(stream, length: int) -> bytes:
        data = bytearray()
        while len(data) < length:
            chunk = stream.read(length - len(data))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
        return bytes(data)

    def wav_bytes(self, start: float, end: float) -> bytes | None:
        duration = max(0, end - start)
        if duration <= 0:
            return None
        output = bytearray(int(duration * CHANNEL_BYTES_PER_SECOND))
        with self.lock:
            chunks = list(self.chunks)
        copied = False
        for chunk_start, chunk in chunks:
            chunk_end = chunk_start + len(chunk) / CHANNEL_BYTES_PER_SECOND
            overlap_start = max(start, chunk_start)
            overlap_end = min(end, chunk_end)
            if overlap_end <= overlap_start:
                continue
            source_start = int((overlap_start - chunk_start) * CHANNEL_BYTES_PER_SECOND)
            source_end = int((overlap_end - chunk_start) * CHANNEL_BYTES_PER_SECOND)
            target_start = int((overlap_start - start) * CHANNEL_BYTES_PER_SECOND)
            target_end = min(len(output), target_start + source_end - source_start)
            if target_end > target_start:
                output[target_start:target_end] = chunk[source_start:source_start + target_end - target_start]
                copied = True
        if not copied:
            return None
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(SAMPLE_RATE)
            wav.writeframes(output)
        return buffer.getvalue()
