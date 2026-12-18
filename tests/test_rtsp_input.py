import os
import stat
import subprocess
import unittest
from unittest.mock import patch

from surveillance import segments
from surveillance.frame_source import FFmpegFrameSource
from surveillance.rtsp_input import PrivateRtspInput, redact, rtsp_input

URL = "rtsp://admin:s3cr%21t@192.0.2.10:554/h264Preview_01_main"


class PrivateRtspInputTests(unittest.TestCase):
    def test_url_and_options_go_in_a_private_file_not_the_arguments(self):
        with rtsp_input(URL, 10_000_000) as camera:
            self.assertNotIn("s3cr", " ".join(camera.args))
            self.assertEqual(camera.args[:2], ["-f", "concat"])
            self.assertEqual(camera.args[-2:], ["-i", camera.path])
            self.assertEqual(stat.S_IMODE(os.stat(camera.path).st_mode), 0o600)
            with open(camera.path, encoding="utf-8") as handle:
                self.assertEqual(
                    handle.read(),
                    f"ffconcat version 1.0\nfile '{URL}'\n"
                    "option rtsp_transport tcp\noption timeout 10000000\n",
                )
        self.assertFalse(os.path.exists(camera.path))

    def test_single_quotes_are_escaped(self):
        with PrivateRtspInput("rtsp://cam/it's", {}) as camera:
            with open(camera.path, encoding="utf-8") as handle:
                self.assertIn("file 'rtsp://cam/it'\\''s'\n", handle.read())

    def test_line_breaks_are_refused(self):
        with self.assertRaises(ValueError):
            PrivateRtspInput("rtsp://cam/x\nfile '/etc/passwd'", {})

    def test_redact_hides_url_credentials_and_input_file(self):
        line = (
            "/tmp/watchtower-camera-ab_12.ffconcat: Connection refused "
            f"{URL} rtsp://other:pw@cam/x"
        )
        cleaned = redact(line, URL)
        self.assertEqual(cleaned, "<camera>: Connection refused <camera> rtsp://***@cam/x")


class CallerTests(unittest.TestCase):
    def test_probe_never_passes_the_url_as_an_argument(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            self.assertTrue(os.path.exists(command[command.index("-i") + 1]))
            return subprocess.CompletedProcess(command, 0, stdout="codec_type=video|codec_name=h264", stderr="")

        with patch("surveillance.segments.subprocess.run", side_effect=run):
            segments.probe_stream("ffmpeg", URL)
        self.assertNotIn("s3cr", " ".join(calls[0]))
        self.assertFalse(os.path.exists(calls[0][calls[0].index("-i") + 1]))

    def test_frame_source_removes_its_input_file_on_close(self):
        source = FFmpegFrameSource("ffmpeg", URL, 8, False)
        process = unittest.mock.MagicMock()
        process.poll.return_value = 0
        with patch("surveillance.frame_source.subprocess.Popen", return_value=process) as popen, \
                patch("surveillance.frame_source._Y4MReader"), \
                patch("surveillance.frame_source._grow_pipe"):
            source.open()
        command = popen.call_args.args[0]
        path = command[command.index("-i") + 1]
        self.assertNotIn("s3cr", " ".join(command))
        self.assertTrue(os.path.exists(path))
        source.close()
        self.assertFalse(os.path.exists(path))

    def test_frame_source_removes_its_input_file_when_ffmpeg_cannot_start(self):
        source = FFmpegFrameSource("ffmpeg", URL, 8, False)
        with patch("surveillance.frame_source.subprocess.Popen", side_effect=OSError("missing")) as popen, \
                self.assertRaises(OSError):
            source.open()
        command = popen.call_args.args[0]
        self.assertFalse(os.path.exists(command[command.index("-i") + 1]))
        self.assertIsNone(source._input)


if __name__ == "__main__":
    unittest.main()
