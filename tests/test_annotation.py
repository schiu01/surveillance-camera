import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from surveillance import annotation
from surveillance.annotation import ClipAnnotator, ClipInfo, encode_command, output_size, probe_clip
from surveillance.detection import Detection


def ffprobe_result(payload):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")


class OutputSizeTests(unittest.TestCase):
    def test_scales_down_to_the_configured_width_keeping_aspect(self):
        self.assertEqual(output_size(ClipInfo(4512, 2512, 10.0, True), 2560), (2560, 1426))

    def test_never_scales_up(self):
        self.assertEqual(output_size(ClipInfo(1280, 720, 10.0, False), 2560), (1280, 720))


class ProbeTests(unittest.TestCase):
    def test_frame_rate_comes_from_frames_over_duration(self):
        payload = {"streams": [
            {"codec_type": "video", "width": 4512, "height": 2512, "nb_frames": "106",
             "duration": "10.6", "avg_frame_rate": "359/12"},
            {"codec_type": "audio"},
        ], "format": {"duration": "10.7"}}
        with patch("surveillance.annotation.subprocess.run", return_value=ffprobe_result(payload)):
            info = probe_clip("ffmpeg", Path("clip.mp4"))
        self.assertEqual((info.width, info.height, info.has_audio), (4512, 2512, True))
        self.assertAlmostEqual(info.frame_rate, 10.0)

    def test_quarter_turn_rotation_swaps_the_displayed_size(self):
        payload = {"streams": [{
            "codec_type": "video", "width": 1920, "height": 1080, "nb_frames": "20", "duration": "2",
            "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
        }], "format": {}}
        with patch("surveillance.annotation.subprocess.run", return_value=ffprobe_result(payload)):
            info = probe_clip("ffmpeg", Path("clip.mp4"))
        self.assertEqual((info.width, info.height, info.has_audio), (1080, 1920, False))


class EncodeCommandTests(unittest.TestCase):
    def test_keeps_the_original_audio_and_encodes_browser_friendly_h264(self):
        command = encode_command("ffmpeg", Path("in.mp4"), ClipInfo(100, 50, 10.0, True), (100, 50), Path("o.mp4"))
        self.assertEqual(command[command.index("-c:v") + 1], "libx264")
        self.assertEqual(command[command.index("-c:a") + 1], "copy")
        self.assertIn("1:a:0", command)
        self.assertEqual(command[command.index("-s") + 1], "100x50")

    def test_no_audio_input_without_audio(self):
        command = encode_command("ffmpeg", Path("in.mp4"), ClipInfo(100, 50, 10.0, False), (100, 50), Path("o.mp4"))
        self.assertNotIn("-c:a", command)
        self.assertEqual(command.count("-i"), 1)


class FakeDatabase:
    def __init__(self, events):
        self.events = {event["id"]: dict(event, overlay_state="pending") for event in events}

    def next_pending_overlay(self):
        pending = [e for e in self.events.values() if e["overlay_state"] == "pending"]
        return dict(min(pending, key=lambda e: e["id"])) if pending else None

    def set_overlay_state(self, event_id, state):
        self.events[event_id]["overlay_state"] = state

    def get_event(self, event_id):
        return self.events.get(event_id)

    def overlay_counts(self):
        states = [e["overlay_state"] for e in self.events.values()]
        return {"pending": states.count("pending"), "failed": states.count("failed")}


class FakeDetector:
    def __init__(self):
        self.frames = 0

    def detect(self, frame):
        self.frames += 1
        return [Detection("person", "person", 0.9, (10, 10, 60, 90))]


class AnnotatorTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.storage = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def make_clip(self, name="clip.mp4", seconds=1, audio=True):
        path = self.storage / name
        command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                   "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=10:duration={seconds}"]
        if audio:
            command += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                        "-c:a", "aac", "-shortest"]
        subprocess.run(command + ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
        return path

    def test_draws_boxes_and_replaces_the_clip(self):
        clip = self.make_clip()
        before = clip.read_bytes()
        database = FakeDatabase([{"id": 1, "video_path": "clip.mp4", "duration": 1.0}])
        detector = FakeDetector()
        annotator = ClipAnnotator(database, detector, self.storage, "ffmpeg", output_width=160)
        self.assertTrue(annotator.process(database.next_pending_overlay()))
        self.assertEqual(database.events[1]["overlay_state"], "done")
        self.assertEqual(detector.frames, 10)
        self.assertNotEqual(clip.read_bytes(), before)
        info = probe_clip("ffmpeg", clip)
        self.assertEqual((info.width, info.height, info.has_audio), (160, 90, True))
        self.assertEqual(sorted(p.name for p in self.storage.iterdir()), ["clip.mp4"])
        self.assertEqual(annotator.status()["processed"], 1)

    def test_unreadable_clip_is_marked_failed_and_kept(self):
        clip = self.storage / "broken.mp4"
        clip.write_bytes(b"not a video")
        database = FakeDatabase([{"id": 2, "video_path": "broken.mp4", "duration": 3.0}])
        annotator = ClipAnnotator(database, FakeDetector(), self.storage, "ffmpeg", output_width=160)
        with self.assertLogs("surveillance.annotation", level="ERROR"):
            self.assertFalse(annotator.process(database.next_pending_overlay()))
        self.assertEqual(database.events[2]["overlay_state"], "failed")
        self.assertEqual(clip.read_bytes(), b"not a video")
        self.assertEqual(annotator.status()["failed"], 1)

    def test_clip_deleted_during_processing_is_not_recreated(self):
        self.make_clip(audio=False)
        database = FakeDatabase([{"id": 3, "video_path": "clip.mp4", "duration": 1.0}])
        event = database.next_pending_overlay()
        database.events.clear()
        annotator = ClipAnnotator(database, FakeDetector(), self.storage, "ffmpeg", output_width=160)
        self.assertFalse(annotator.process(event))
        self.assertEqual(sorted(p.name for p in self.storage.iterdir()), ["clip.mp4"])

    def test_worker_processes_pending_clips_in_order(self):
        self.make_clip("a.mp4", audio=False)
        self.make_clip("b.mp4", audio=False)
        database = FakeDatabase([
            {"id": 5, "video_path": "b.mp4", "duration": 1.0},
            {"id": 4, "video_path": "a.mp4", "duration": 1.0},
        ])
        annotator = ClipAnnotator(database, FakeDetector(), self.storage, "ffmpeg", output_width=160)
        order = []
        original = annotator.process

        def record(event):
            order.append(event["id"])
            result = original(event)
            if len(order) == 2:
                annotator._stop.set()
            return result

        annotator.process = record
        annotator._run()
        self.assertEqual(order, [4, 5])
        self.assertEqual({e["overlay_state"] for e in database.events.values()}, {"done"})

    def test_width_zero_turns_the_overlay_off(self):
        with patch.dict("os.environ", {"RECORDING_OVERLAY_WIDTH": "0"}):
            self.assertEqual(annotation.output_width_from_env(), 0)
        self.assertFalse(ClipAnnotator(None, None, self.storage, "ffmpeg", 0).enabled)


if __name__ == "__main__":
    unittest.main()
