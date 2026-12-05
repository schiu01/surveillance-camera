import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance.config import CameraConfig
from surveillance.detection import Detection
from surveillance.recorder import EventRecorder, FrameSample, VideoEncoder


class FakeWriter:
    def __init__(self):
        self.released = False
        self.frames = []

    def release(self):
        self.released = True

    def write(self, frame):
        self.frames.append(frame)


class FakeExecutor:
    def __init__(self):
        self.submissions = []

    def submit(self, function, argument):
        self.submissions.append((function, argument))


class EventRecorderTests(unittest.TestCase):
    def create_recorder(self):
        return EventRecorder(
            CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main"),
            SimpleNamespace(
                capture_fps=8, event_absence_seconds=3, event_max_seconds=25
            ),
            object(),
            FakeExecutor(),
            None,
            "libx264",
        )

    def test_waits_three_seconds_after_the_last_detection_before_finishing(self):
        recorder = self.create_recorder()
        recorder.writer = FakeWriter()
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 103.0
        recorder.last_detected = 105.0

        self.assertFalse(recorder.should_finish(107.99))
        self.assertTrue(recorder.should_finish(108.0))

    def test_uses_configured_quiet_time_after_the_last_detection(self):
        recorder = self.create_recorder()
        recorder.writer = FakeWriter()
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 103.0
        recorder.last_detected = 105.0
        recorder.settings.event_absence_seconds = 6

        self.assertFalse(recorder.should_finish(110.99))
        self.assertTrue(recorder.should_finish(111.0))

    def test_detected_stationary_object_keeps_recording_open(self):
        recorder = self.create_recorder()
        recorder.writer = FakeWriter()
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 103.0
        recorder.last_detected = 105.0
        vehicle = Detection("car", "vehicle", 0.9, (100, 100, 300, 300))

        with patch("surveillance.recorder.cv2.imdecode", return_value=object()):
            recorder.write(FrameSample(108.0, b"frame", "present"), [vehicle])

        self.assertEqual(recorder.last_detected, 108.0)
        self.assertFalse(recorder.should_finish(108.0))

    def test_stops_ten_seconds_after_the_trigger_when_object_remains_detected(self):
        recorder = self.create_recorder()
        recorder.writer = FakeWriter()
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 103.0
        recorder.last_detected = 112.9
        recorder.settings.event_absence_seconds = 30

        self.assertFalse(recorder.should_finish(112.99))
        self.assertTrue(recorder.should_finish(113.0))

    def test_maximum_clip_length_includes_preroll(self):
        recorder = self.create_recorder()
        writer = FakeWriter()
        recorder.writer = writer
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 115.0
        recorder.last_detected = 122.0
        recorder.settings.event_absence_seconds = 30
        recorder.settings.event_max_seconds = 40

        self.assertFalse(recorder.should_finish(124.99))
        self.assertTrue(recorder.should_finish(125.0))
        with patch("surveillance.recorder.cv2.imdecode", return_value=object()):
            recorder._write(FrameSample(130.0, b"frame", "end"))
        self.assertEqual(len(writer.frames), 25 * 8)

    def test_duplicates_frames_to_preserve_elapsed_duration(self):
        recorder = self.create_recorder()
        writer = FakeWriter()
        recorder.writer = writer
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 100.0
        frame = object()

        with patch("surveillance.recorder.cv2.imdecode", return_value=frame):
            recorder._write(FrameSample(100.0, b"frame", "start"))
            recorder._write(FrameSample(100.5, b"frame", "later"))

        self.assertEqual(len(writer.frames), 5)
        self.assertAlmostEqual(
            recorder.frames_written / recorder.settings.capture_fps, 0.625
        )

    def test_finish_sets_clip_end_time_and_submits_finalization(self):
        recorder = self.create_recorder()
        executor = recorder.executor
        writer = FakeWriter()
        recorder.writer = writer
        recorder.video_temp_path = Path("event.mp4")
        recorder.detected_at = "2026-10-31T00:00:00+00:00"
        recorder.started_at = "2026-10-31T00:00:00+00:00"
        recorder.start_monotonic = 100.0
        recorder.detection_monotonic = 103.0
        recorder.frames_written = 40
        recorder.thumbnail = b"thumbnail"
        recorder.counts = {"person": 1, "vehicle": 0, "animal": 0}

        with patch("surveillance.recorder.time.time", return_value=1000.0), patch(
            "surveillance.recorder.time.monotonic", return_value=1002.0
        ):
            recorder.finish(1005.0)

        self.assertTrue(writer.released)
        self.assertIsNone(recorder.writer)
        self.assertTrue(executor.submissions[0][1].ended_at.endswith("00:16:43+00:00"))
        self.assertEqual(executor.submissions[0][1].end_monotonic, 1005.0)
        self.assertEqual(executor.submissions[0][1].video_duration, 5)


class EncodeCommandTests(unittest.TestCase):
    def encode_command(self, encoder):
        recorder = EventRecorder(
            CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main"),
            SimpleNamespace(capture_fps=8, event_absence_seconds=3, event_max_seconds=25, ffmpeg_path="ffmpeg"),
            object(), FakeExecutor(), None, encoder,
        )
        with patch("surveillance.recorder.subprocess.run") as run:
            recorder._encode(Path("in.mp4"), Path("out.mp4"), None)
        return run.call_args.args[0]

    def test_nvenc_scales_oversized_clips_to_the_encoder_limit(self):
        command = self.encode_command("h264_nvenc")
        scale = command[command.index("-vf") + 1]
        self.assertIn("min(4096,iw)", scale)
        self.assertIn("min(4096,ih)", scale)
        self.assertIn("force_original_aspect_ratio=decrease", scale)
        self.assertLess(command.index("-vf"), command.index("-c:v"))

    def test_libx264_keeps_full_resolution(self):
        self.assertNotIn("-vf", self.encode_command("libx264"))

    def test_logs_ffmpeg_error_output_when_encoding_fails(self):
        import subprocess

        recorder = EventRecorder(
            CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main"),
            SimpleNamespace(capture_fps=8, event_absence_seconds=3, event_max_seconds=25, ffmpeg_path="ffmpeg"),
            object(), FakeExecutor(), None, "h264_nvenc",
        )
        failure = subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"No capable devices found")
        with patch("surveillance.recorder.subprocess.run", side_effect=failure), \
                self.assertLogs("surveillance.recorder", level="ERROR") as logs, \
                self.assertRaises(subprocess.CalledProcessError):
            recorder._encode(Path("in.mp4"), Path("out.mp4"), None)
        self.assertIn("No capable devices found", logs.output[0])

    def test_falls_back_to_next_encoder_when_hardware_encoder_fails(self):
        import subprocess

        encoders = (
            VideoEncoder("/usr/local/bin/ffmpeg", "h264_nvenc"),
            VideoEncoder("/usr/bin/ffmpeg", "libx264"),
        )
        recorder = EventRecorder(
            CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main"),
            SimpleNamespace(capture_fps=8, event_absence_seconds=3, event_max_seconds=25, ffmpeg_path="ffmpeg"),
            object(), FakeExecutor(), None, encoders,
        )
        failure = subprocess.CalledProcessError(171, ["ffmpeg"], stderr=b"Driver/library version mismatch")
        with patch("surveillance.recorder.subprocess.run", side_effect=[failure, None]) as run, \
                self.assertLogs("surveillance.recorder", level="WARNING"):
            recorder._encode(Path("in.mp4"), Path("out.mp4"), None)
        fallback = run.call_args_list[1].args[0]
        self.assertEqual(fallback[0], "/usr/bin/ffmpeg")
        self.assertEqual(fallback[fallback.index("-c:v") + 1], "libx264")
        self.assertNotIn("-vf", fallback)

    def test_raises_when_every_encoder_fails(self):
        import subprocess

        encoders = (VideoEncoder("a", "h264_nvenc"), VideoEncoder("b", "libx264"))
        recorder = EventRecorder(
            CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main"),
            SimpleNamespace(capture_fps=8, event_absence_seconds=3, event_max_seconds=25, ffmpeg_path="ffmpeg"),
            object(), FakeExecutor(), None, encoders,
        )
        failure = subprocess.CalledProcessError(1, ["ffmpeg"], stderr=b"boom")
        with patch("surveillance.recorder.subprocess.run", side_effect=failure) as run, \
                self.assertLogs("surveillance.recorder", level="ERROR"), \
                self.assertRaises(subprocess.CalledProcessError):
            recorder._encode(Path("in.mp4"), Path("out.mp4"), None)
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
