import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from surveillance import segments
from surveillance.segments import (
    ClipUnavailableError, Segment, SegmentBuffer, StreamInfo, build_clip_command,
    build_segment_command,
)

HEVC_AAC = StreamInfo("hevc", 4512, 2512, "aac")
H264_ALAW = StreamInfo("h264", 3840, 2160, "pcm_alaw")


def option(command, name):
    return command[command.index(name) + 1]


class SegmentCommandTests(unittest.TestCase):
    def test_copies_video_and_audio_into_keyframe_aligned_segments(self):
        command = build_segment_command("ffmpeg", ["-i", "camera.ffconcat"], HEVC_AAC, True, Path("/b/s_%06d.ts"))
        self.assertEqual(option(command, "-c"), "copy")
        self.assertEqual(option(command, "-bsf:v"), "hevc_mp4toannexb")
        self.assertEqual(option(command, "-f"), "segment")
        self.assertEqual(option(command, "-segment_format"), "mpegts")
        self.assertIn("0:a:0", command)
        self.assertEqual(command[-1], "/b/s_%06d.ts")

    def test_leaves_audio_out_when_disabled(self):
        command = build_segment_command("ffmpeg", ["-i", "camera.ffconcat"], HEVC_AAC, False, Path("s.ts"))
        self.assertNotIn("0:a:0", command)

    def test_uses_the_h264_filter_for_h264_cameras(self):
        command = build_segment_command("ffmpeg", ["-i", "camera.ffconcat"], H264_ALAW, True, Path("s.ts"))
        self.assertEqual(option(command, "-bsf:v"), "h264_mp4toannexb")


class ClipCommandTests(unittest.TestCase):
    def test_hevc_is_tagged_for_browsers_and_aac_is_copied(self):
        command = build_clip_command("ffmpeg", Path("l.txt"), 12.5, HEVC_AAC, True, 0, Path("o.mp4"))
        self.assertEqual(option(command, "-c:v"), "copy")
        self.assertEqual(option(command, "-tag:v"), "hvc1")
        self.assertEqual(option(command, "-c:a"), "copy")
        self.assertEqual(option(command, "-t"), "12.500")
        self.assertNotIn("-display_rotation:v", command)

    def test_other_audio_is_converted_to_aac(self):
        command = build_clip_command("ffmpeg", Path("l.txt"), 5, H264_ALAW, True, 0, Path("o.mp4"))
        self.assertEqual(option(command, "-c:a"), "aac")
        self.assertNotIn("-tag:v", command)

    def test_clockwise_rotation_becomes_counterclockwise_display_rotation(self):
        command = build_clip_command("ffmpeg", Path("l.txt"), 5, HEVC_AAC, False, 90, Path("o.mp4"))
        self.assertEqual(option(command, "-display_rotation:v"), "-90")
        self.assertLess(command.index("-display_rotation:v"), command.index("-i"))
        self.assertNotIn("0:a:0", command)


class SegmentBufferTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.directory = Path(self.folder.name)
        self.buffer = SegmentBuffer("front", "rtsp://user:secret@cam/main", "ffmpeg", self.directory, True)
        self.buffer.info = HEVC_AAC

    def tearDown(self):
        self.folder.cleanup()

    def add(self, name, start, end):
        path = self.directory / name
        path.write_bytes(b"ts")
        self.buffer._segments.append(Segment(path, start, end))
        return path

    def test_discovered_segment_closes_the_previous_one(self):
        self.add("s0001_000000.ts", 10.0, None)
        (self.directory / "s0001_000001.ts").write_bytes(b"ts")
        seen = {"s0001_000000.ts"}
        with patch("surveillance.segments.time.monotonic", return_value=12.0):
            self.buffer._discover("s0001_", seen)
        first, second = self.buffer._segments
        self.assertEqual(first.end, 12.0)
        self.assertEqual((second.start, second.end), (12.0, None))
        self.assertIsNotNone(self.buffer.last_segment_at)

    def test_first_segment_of_a_connection_is_never_used(self):
        (self.directory / "s0002_000000.ts").write_bytes(b"ts")
        seen = set()
        with patch("surveillance.segments.time.monotonic", return_value=50.0):
            self.buffer._discover("s0002_", seen)
        (self.directory / "s0002_000001.ts").write_bytes(b"ts")
        with patch("surveillance.segments.time.monotonic", return_value=55.0):
            self.buffer._discover("s0002_", seen)
        self.assertEqual([s.usable for s in self.buffer._segments], [False, True])
        with patch("surveillance.segments.time.monotonic", return_value=200.0), \
                patch("surveillance.segments.subprocess.run"):
            covered = self.buffer.write_clip(50.0, 60.0, self.directory / "out.mp4")
        self.assertEqual(covered, (55.0, 60.0))

    def test_prunes_segments_past_retention_but_keeps_the_newest(self):
        old = self.add("a.ts", 0.0, 2.0)
        newest = self.add("b.ts", 2.0, None)
        with patch("surveillance.segments.time.monotonic", return_value=500.0):
            self.buffer._prune()
        self.assertFalse(old.exists())
        self.assertTrue(newest.exists())
        self.assertEqual(len(self.buffer._segments), 1)

    def test_clip_starts_at_the_keyframe_before_the_window_and_trims_the_end(self):
        self.add("a.ts", 90.0, 92.0)
        first = self.add("b.ts", 92.0, 94.0)
        last = self.add("c.ts", 94.0, 96.0)
        self.add("d.ts", 96.0, None)
        destination = self.directory / "out.mp4"
        with patch("surveillance.segments.time.monotonic", return_value=200.0), \
                patch("surveillance.segments.subprocess.run") as run:
            covered = self.buffer.write_clip(93.0, 95.5, destination)
        self.assertEqual(covered, (92.0, 95.5))
        command = run.call_args.args[0]
        self.assertEqual(option(command, "-t"), "3.500")
        self.assertFalse(destination.with_name(".out.segments.txt").exists())

    def test_clip_lists_only_overlapping_segments(self):
        self.add("a.ts", 90.0, 92.0)
        first = self.add("b.ts", 92.0, 94.0)
        last = self.add("c.ts", 94.0, None)
        listed = []

        def capture(command, **kwargs):
            listed.append(Path(option(command, "-i")).read_text())

        with patch("surveillance.segments.time.monotonic", return_value=200.0), \
                patch("surveillance.segments.subprocess.run", side_effect=capture):
            covered = self.buffer.write_clip(93.0, 199.0, self.directory / "out.mp4")
        self.assertEqual(listed[0], f"file '{first.as_posix()}'\nfile '{last.as_posix()}'\n")
        self.assertEqual(covered, (92.0, 199.0))  # the open segment runs up to now

    def test_waits_for_video_past_the_clip_end(self):
        self.add("a.ts", 90.0, None)
        with patch("surveillance.segments.time.monotonic", return_value=100.0), \
                patch("surveillance.segments.time.sleep") as sleep, \
                patch("surveillance.segments.subprocess.run"):
            self.buffer.write_clip(95.0, 100.0, self.directory / "out.mp4")
        sleep.assert_called_once_with(segments.CLIP_SETTLE_SECONDS)

    def test_no_buffered_video_raises(self):
        self.buffer.last_error = "Connection refused"
        with patch("surveillance.segments.time.monotonic", return_value=200.0), \
                self.assertRaisesRegex(ClipUnavailableError, "Connection refused"):
            self.buffer.write_clip(93.0, 95.0, self.directory / "out.mp4")

    def test_failed_assembly_is_logged_and_raised(self):
        self.add("a.ts", 90.0, None)
        failure = subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"Invalid data found")
        with patch("surveillance.segments.time.monotonic", return_value=200.0), \
                patch("surveillance.segments.subprocess.run", side_effect=failure), \
                self.assertLogs("surveillance.segments", level="ERROR") as logs, \
                self.assertRaises(subprocess.CalledProcessError):
            self.buffer.write_clip(93.0, 95.0, self.directory / "out.mp4")
        self.assertIn("Invalid data found", logs.output[0])

    def test_keyframe_interval_is_the_median_finished_segment_length(self):
        self.add("a.ts", 0.0, 2.0)
        self.add("b.ts", 2.0, 4.1)
        self.add("c.ts", 4.1, 10.0)
        self.add("d.ts", 10.0, None)
        self.assertAlmostEqual(self.buffer.keyframe_interval(), 2.1)

    def test_disabling_stops_ffmpeg(self):
        process = unittest.mock.Mock()
        process.poll.return_value = None
        self.buffer._process = process
        self.buffer.set_enabled(False)
        process.terminate.assert_called_once()
        self.assertFalse(self.buffer.status()["enabled"])


class ProbeTests(unittest.TestCase):
    def test_reads_codecs_and_size(self):
        output = (
            "index=0|codec_name=hevc|codec_type=video|width=4512|height=2512\n"
            "index=1|codec_name=aac|codec_type=audio|width=N/A|height=N/A\n"
        )
        completed = subprocess.CompletedProcess([], 0, stdout=output, stderr="")
        with patch("surveillance.segments.subprocess.run", return_value=completed):
            info = segments.probe_stream("ffmpeg", "rtsp://cam/main")
        self.assertEqual(info, HEVC_AAC)

    def test_failure_hides_the_camera_password(self):
        completed = subprocess.CompletedProcess(
            [], 1, stdout="", stderr="rtsp://admin:secret@10.0.0.2/main: Connection refused\n",
        )
        with patch("surveillance.segments.subprocess.run", return_value=completed), \
                self.assertRaises(RuntimeError) as raised:
            segments.probe_stream("ffmpeg", "rtsp://admin:secret@10.0.0.2/other")
        self.assertNotIn("secret", str(raised.exception))
        self.assertIn("Connection refused", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
