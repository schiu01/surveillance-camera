import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance.config import CameraConfig
from surveillance.detection import Detection
from surveillance.recorder import EventRecorder, FrameSample
from surveillance.segments import ClipUnavailableError


class FakeExecutor:
    def __init__(self):
        self.submissions = []

    def submit(self, function, argument):
        self.submissions.append((function, argument))


class FakeSegments:
    def __init__(self, result=(98.0, 110.0), error=None):
        self.result = result
        self.error = error
        self.calls = []

    def write_clip(self, start, end, destination, rotation=0):
        self.calls.append((start, end, destination, rotation))
        if self.error:
            raise self.error
        destination.write_bytes(b"mp4")
        return self.result


class FakeDatabase:
    def __init__(self):
        self.events = []

    def add_event(self, event):
        self.events.append(event)


CAMERA = CameraConfig("front", "Front Door", "192.0.2.10", "", "", "/main")


class EventRecorderTests(unittest.TestCase):
    def create_recorder(self, segments=None, database=None, storage_dir=None):
        return EventRecorder(
            CAMERA,
            SimpleNamespace(
                capture_fps=8, event_absence_seconds=3, event_max_seconds=25,
                storage_dir=storage_dir or Path("."),
            ),
            database or object(),
            FakeExecutor(),
            segments or FakeSegments(),
        )

    def open_clip(self, recorder, start=100.0, detection=103.0, last=105.0):
        recorder.start(
            [FrameSample(start, b"first", "2026-12-18T12:00:00Z"),
             FrameSample(detection, b"thumb", "2026-12-18T12:00:03Z")],
            [Detection("person", "person", 0.9, (0, 0, 10, 10))],
        )
        recorder.last_detected = last

    def test_start_uses_the_buffered_preroll_and_last_sample(self):
        recorder = self.create_recorder()
        self.open_clip(recorder)
        self.assertTrue(recorder.active)
        self.assertEqual(recorder.start_monotonic, 100.0)
        self.assertEqual(recorder.detection_monotonic, 103.0)
        self.assertEqual(recorder.thumbnail, b"thumb")
        self.assertEqual(recorder.detected_at, "2026-12-18T12:00:03Z")
        self.assertEqual(recorder.counts["person"], 1)

    def test_waits_three_seconds_after_the_last_detection_before_finishing(self):
        recorder = self.create_recorder()
        self.open_clip(recorder)
        self.assertFalse(recorder.should_finish(107.99))
        self.assertTrue(recorder.should_finish(108.0))

    def test_uses_configured_quiet_time_after_the_last_detection(self):
        recorder = self.create_recorder()
        self.open_clip(recorder)
        recorder.settings.event_absence_seconds = 6
        self.assertFalse(recorder.should_finish(110.99))
        self.assertTrue(recorder.should_finish(111.0))

    def test_detected_stationary_object_keeps_recording_open(self):
        recorder = self.create_recorder()
        self.open_clip(recorder)
        vehicle = Detection("car", "vehicle", 0.9, (100, 100, 300, 300))
        recorder.write(FrameSample(108.0, b"frame", "present"), [vehicle])
        self.assertEqual(recorder.last_detected, 108.0)
        self.assertEqual(recorder.counts["vehicle"], 1)
        self.assertFalse(recorder.should_finish(108.0))

    def test_stops_ten_seconds_after_the_trigger_when_object_remains_detected(self):
        recorder = self.create_recorder()
        self.open_clip(recorder, last=112.9)
        recorder.settings.event_absence_seconds = 30
        self.assertFalse(recorder.should_finish(112.99))
        self.assertTrue(recorder.should_finish(113.0))

    def test_maximum_clip_length_includes_preroll(self):
        recorder = self.create_recorder()
        self.open_clip(recorder, detection=115.0, last=122.0)
        recorder.settings.event_absence_seconds = 30
        recorder.settings.event_max_seconds = 40
        self.assertFalse(recorder.should_finish(124.99))
        self.assertTrue(recorder.should_finish(125.0))
        recorder.finish(130.0)
        self.assertEqual(recorder.executor.submissions[0][1].end_monotonic, 125.0)

    def test_inactive_recorder_never_finishes(self):
        recorder = self.create_recorder()
        self.assertFalse(recorder.should_finish(1000.0))
        recorder.finish(1000.0)
        self.assertEqual(recorder.executor.submissions, [])

    def test_finish_submits_the_clip_window_and_rotation(self):
        recorder = self.create_recorder()
        recorder.rotation = 90
        self.open_clip(recorder)
        recorder.finish(108.0)
        self.assertFalse(recorder.active)
        clip = recorder.executor.submissions[0][1]
        self.assertEqual((clip.start_monotonic, clip.end_monotonic), (100.0, 108.0))
        self.assertEqual(clip.rotation, 90)
        self.assertEqual(clip.thumbnail, b"thumb")
        self.assertEqual(recorder.counts["person"], 0)

    def test_persist_saves_the_clip_with_the_times_the_video_covers(self):
        with tempfile.TemporaryDirectory() as folder:
            database = FakeDatabase()
            segments = FakeSegments(result=(98.0, 108.0))
            recorder = self.create_recorder(segments, database, Path(folder))
            self.open_clip(recorder)
            recorder.finish(108.0)
            function, clip = recorder.executor.submissions[0]
            with patch("surveillance.recorder.time.time", return_value=2000.0), \
                    patch("surveillance.recorder.time.monotonic", return_value=110.0):
                function(clip)
            event = database.events[0]
            self.assertEqual(event["duration"], 10.0)
            self.assertEqual(event["clip_start"], "1970-01-01T00:33:08+00:00")  # 2000 - 12 s
            self.assertEqual(event["clip_end"], "1970-01-01T00:33:18+00:00")
            self.assertTrue((Path(folder) / event["video_path"]).is_file())
            self.assertEqual((Path(folder) / event["thumbnail_path"]).read_bytes(), b"thumb")
            self.assertEqual(recorder.clips_saved, 1)
            self.assertEqual(segments.calls[0][:2], (100.0, 108.0))

    def test_saved_clip_waits_for_boxes_when_an_annotator_is_attached(self):
        with tempfile.TemporaryDirectory() as folder:
            database = FakeDatabase()
            recorder = self.create_recorder(FakeSegments(result=(98.0, 108.0)), database, Path(folder))
            woken = []
            recorder.on_clip_saved = lambda: woken.append(True)
            self.open_clip(recorder)
            recorder.finish(108.0)
            function, clip = recorder.executor.submissions[0]
            function(clip)
            self.assertEqual(database.events[0]["overlay_state"], "pending")
            self.assertEqual(woken, [True])

    def test_without_an_annotator_clips_are_done_at_once(self):
        with tempfile.TemporaryDirectory() as folder:
            database = FakeDatabase()
            recorder = self.create_recorder(FakeSegments(result=(98.0, 108.0)), database, Path(folder))
            self.open_clip(recorder)
            recorder.finish(108.0)
            function, clip = recorder.executor.submissions[0]
            function(clip)
            self.assertEqual(database.events[0]["overlay_state"], "done")

    def test_persist_records_a_failure_when_no_video_is_buffered(self):
        with tempfile.TemporaryDirectory() as folder:
            database = FakeDatabase()
            segments = FakeSegments(error=ClipUnavailableError("No buffered video."))
            recorder = self.create_recorder(segments, database, Path(folder))
            self.open_clip(recorder)
            recorder.finish(108.0)
            function, clip = recorder.executor.submissions[0]
            with self.assertLogs("surveillance.recorder", level="ERROR"):
                function(clip)
            self.assertEqual(database.events, [])
            self.assertEqual(recorder.clips_failed, 1)
            self.assertEqual(recorder.last_failure, "No buffered video.")
            self.assertEqual([p for p in Path(folder).rglob("*") if p.is_file()], [])


if __name__ == "__main__":
    unittest.main()
