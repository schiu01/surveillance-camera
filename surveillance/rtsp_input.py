"""Give FFmpeg a camera's RTSP URL without putting its credentials on the command line.

Any local user can read a process's arguments (``ps``, ``/proc/<pid>/cmdline``), so an
``rtsp://user:password@...`` argument leaks the camera password. Instead the URL is
written to a private (0600) ffconcat file that FFmpeg reads through its concat demuxer;
the command line only shows that file's path. The RTSP input options go in the same file,
because the concat demuxer, not the command line, opens the camera stream.

The file lives only as long as the FFmpeg/ffprobe process that reads it.
"""

import os
import re
import tempfile

# The concat demuxer only opens nested URLs whose protocols are whitelisted.
_PROTOCOLS = "file,rtsp,rtsps,rtp,srtp,tcp,udp,tls,crypto"
_PREFIX = "watchtower-camera-"
_URL_CREDENTIALS = re.compile(r"(\w+://)[^/@\s]*@")
_INPUT_FILE = re.compile(r"\S*" + _PREFIX + r"\w+\.ffconcat")


def redact(text: str, url: str) -> str:
    """FFmpeg output with the camera URL, any URL credentials, and the input file hidden."""
    text = _INPUT_FILE.sub("<camera>", text.replace(url, "<camera>"))
    return _URL_CREDENTIALS.sub(r"\1***@", text)


class PrivateRtspInput:
    """A 0600 ffconcat file holding one RTSP URL; use :attr:`args` in place of ``-i URL``."""

    def __init__(self, url: str, options: dict[str, str]):
        if any(char in url for char in "\r\n\0"):
            raise ValueError("Camera URL contains a line break or NUL character.")
        quoted = url.replace("'", "'\\''")
        lines = ["ffconcat version 1.0", f"file '{quoted}'"]
        lines.extend(f"option {name} {value}" for name, value in options.items())
        fd, self.path = tempfile.mkstemp(prefix=_PREFIX, suffix=".ffconcat")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
        except BaseException:
            self.close()
            raise

    @property
    def args(self) -> list[str]:
        return ["-f", "concat", "-safe", "0", "-protocol_whitelist", _PROTOCOLS, "-i", self.path]

    def close(self) -> None:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    def __enter__(self) -> "PrivateRtspInput":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def rtsp_input(url: str, timeout_microseconds: int) -> PrivateRtspInput:
    """The camera input over RTSP/TCP with an I/O timeout, as the app always opens it."""
    return PrivateRtspInput(url, {"rtsp_transport": "tcp", "timeout": str(timeout_microseconds)})
