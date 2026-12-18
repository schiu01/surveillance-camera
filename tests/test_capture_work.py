"""The capture loop does per-frame work (conversion, JPEG encoding) only when it is needed."""

import itertools
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from surveillance import camera as camera_module
from surveillance.camera import CameraWorker, _CorrectedFrame
from surveillance.capture_policy import CameraCaptureSettings, FrameTransformer
from surveillance.detection import Detection
from surveillance.frame_source import FramePair

CAR = Detection("car", "vehicle", 0.9, (10, 10, 40, 30))


class SpyPair(FramePair):
    def __init__(self):
        super().__init__(np.zeros((72, 64), np.uint8), np.zeros((36, 32), np.uint8))
        self.full_calls = self.analysis_calls = 0

    def full(self):
        self.full_calls += 1
        return super().full()

    def analysis(self):
        self.analysis_calls += 1
        return super().analysis()


class FakeSource:
    decoder = "nvdec"
    resolution = (64, 48)

    def __init__(self, worker, pairs, hardware_jpeg=None):
        self.worker, self.pairs = worker, list(pairs)
        self.hardware_jpeg = hardware_jpeg
        self.jpeg_requests = []

    def set_jpeg(self, enabled):
        self.jpeg_requests.append(enabled)

    def latest_jpeg(self, max_age):
        return self.hardware_jpeg if self.jpeg_requests and self.jpeg_requests[-1] else None

    def read(self):
        if self.pairs:
            return self.pairs.pop(0)
        self.worker.stop_event.set()
        return None

    def last_error(self):
        return ""

    def close(self):
        pass


class CaptureWorkTests(unittest.TestCase):
    def setUp(self):
        self.clock = itertools.count(1000.0, 0.25)  # each call moves time on
        patcher = mock.patch.object(camera_module.time, "monotonic", side_effect=lambda: next(self.clock))
        patcher.start()
        self.addCleanup(patcher.stop)

    def worker(self, motion_active=False):
        worker = CameraWorker.__new__(CameraWorker)
        worker.camera = SimpleNamespace(id="front", name="Front")
        worker.settings = SimpleNamespace(capture_fps=8, inference_interval=0.5, motion_threshold=0.015)
        worker.capture_settings = CameraCaptureSettings()
        worker.transformer, worker.analysis_transformer = FrameTransformer(), FrameTransformer()
        worker.frame_lock = threading.Lock()
        worker.frame_ready = threading.Condition(worker.frame_lock)
        worker.latest_jpeg = worker.latest_raw_frame = None
        worker._viewer_seen = float("-inf")
        worker.status_lock = threading.Lock()
        worker.status = {"state": "starting", "last_error": None, "last_frame": None, "decoder": None}
        worker.snapshots = mock.Mock()
        worker.snapshots.is_due.return_value = False
        worker.recorder = mock.Mock(active=False)
        worker.recorder.should_finish.return_value = False
        worker.motion = mock.Mock()
        worker.motion.has_motion.return_value = False
        worker.stationary = mock.Mock()
        worker.stationary.filter.side_effect = lambda detections, now: detections
        worker.detector = mock.Mock()
        worker.detector.detect.return_value = []
        worker.notifications = mock.Mock()
        worker.notifications.observe_detections.return_value = []
        worker.record_animal = True
        worker.recording_active = True
        worker.motion_active = motion_active
        worker._refresh_schedule = lambda now: None
        worker.stop_event = threading.Event()
        worker._source_lock = threading.Lock()
        worker._source = None
        worker._encode_jpeg = mock.Mock(return_value=b"jpeg")
        return worker

    def run_frames(self, worker, count=4, hardware_jpeg=None):
        pairs = [SpyPair() for _ in range(count)]
        self.source = FakeSource(worker, pairs[1:], hardware_jpeg)
        opened = iter([(self.source, pairs[0])])
        worker._open_source = lambda: next(opened, None) or worker.stop_event.set()
        worker._run()
        return pairs

    def test_idle_camera_converts_and_encodes_nothing(self):
        worker = self.worker(motion_active=False)
        pairs = self.run_frames(worker)
        self.assertEqual(sum(p.full_calls + p.analysis_calls for p in pairs), 0)
        worker._encode_jpeg.assert_not_called()
        self.assertIsNone(worker.latest_jpeg)

    def test_motion_detection_converts_only_the_analysis_frame(self):
        worker = self.worker(motion_active=True)
        pairs = self.run_frames(worker)
        self.assertTrue(all(p.analysis_calls == 1 for p in pairs))
        self.assertEqual(sum(p.full_calls for p in pairs), 0)
        worker._encode_jpeg.assert_not_called()

    def test_live_picture_is_made_while_someone_watches(self):
        worker = self.worker()
        worker._viewer_seen = float("inf")  # always watching
        self.run_frames(worker, count=3)
        self.assertEqual(worker._encode_jpeg.call_count, 3)
        self.assertEqual(worker.latest_jpeg, b"jpeg")
        self.assertIsNotNone(worker.latest_raw_frame)

    def test_live_picture_comes_from_the_hardware_jpeg_encoder_when_it_can(self):
        worker = self.worker()
        worker._viewer_seen = float("inf")
        self.run_frames(worker, count=3, hardware_jpeg=b"hardware")
        self.assertEqual(self.source.jpeg_requests, [True, True, True])
        worker._encode_jpeg.assert_not_called()
        self.assertEqual(worker.latest_jpeg, b"hardware")

    def test_live_picture_with_boxes_is_encoded_here(self):
        worker = self.worker(motion_active=True)
        worker._viewer_seen = float("inf")
        worker.motion.has_motion.return_value = True
        worker.detector.detect.return_value = [CAR]
        self.run_frames(worker, count=3, hardware_jpeg=b"hardware")
        self.assertEqual(worker.latest_jpeg, b"jpeg")

    def test_rotated_picture_does_not_use_the_hardware_jpeg(self):
        worker = self.worker()
        worker._viewer_seen = float("inf")
        worker.capture_settings = CameraCaptureSettings(rotation=180)
        self.run_frames(worker, count=2, hardware_jpeg=b"hardware")
        self.assertEqual(self.source.jpeg_requests, [False, False])
        self.assertEqual(worker.latest_jpeg, b"jpeg")

    def test_hardware_jpeg_is_off_while_nobody_watches(self):
        worker = self.worker()
        self.run_frames(worker, count=2, hardware_jpeg=b"hardware")
        self.assertEqual(self.source.jpeg_requests, [False, False])
        self.assertIsNone(worker.latest_jpeg)

    def test_due_snapshot_converts_the_full_frame(self):
        worker = self.worker()
        worker.snapshots.is_due.side_effect = [True, False, False, False]
        pairs = self.run_frames(worker)
        self.assertEqual([p.full_calls for p in pairs], [1, 0, 0, 0])
        worker.snapshots.maybe_capture.assert_called_once()
        worker._encode_jpeg.assert_not_called()

    def test_a_new_clip_gets_a_thumbnail_even_when_nobody_watches(self):
        worker = self.worker(motion_active=True)
        worker.motion.has_motion.return_value = True
        worker.detector.detect.return_value = [CAR]
        worker.notifications.observe_detections.return_value = [CAR]
        worker.recorder.start.side_effect = lambda samples, detections: setattr(worker.recorder, "active", True)
        self.run_frames(worker, count=2)
        worker.recorder.start.assert_called_once()
        samples = worker.recorder.start.call_args.args[0]
        self.assertEqual(samples[-1].jpeg, b"jpeg")
        self.assertEqual(worker._encode_jpeg.call_count, 1)

    def test_alert_thumbnail_is_made_lazily(self):
        worker = self.worker(motion_active=True)
        worker.motion.has_motion.return_value = True
        pairs = self.run_frames(worker, count=1)
        frame_argument = worker.notifications.observe_detections.call_args.args[5]
        self.assertTrue(callable(frame_argument))
        self.assertEqual(pairs[0].full_calls, 0)


class LiveDemandTests(unittest.TestCase):
    def worker(self, state="connected"):
        worker = CameraWorker.__new__(CameraWorker)
        worker.frame_lock = threading.Lock()
        worker.frame_ready = threading.Condition(worker.frame_lock)
        worker.latest_jpeg = worker.latest_raw_frame = None
        worker._viewer_seen = float("-inf")
        worker.status_lock = threading.Lock()
        worker.status = {"state": state}
        return worker

    def test_asking_for_a_frame_starts_the_live_picture_and_waits_for_it(self):
        worker = self.worker()
        self.assertFalse(worker.viewing())

        def capture_loop():
            while not worker.viewing():
                pass
            with worker.frame_ready:
                worker.latest_jpeg = b"fresh"
                worker.frame_ready.notify_all()

        thread = threading.Thread(target=capture_loop)
        thread.start()
        self.assertEqual(worker.get_frame(), b"fresh")
        thread.join()

    def test_a_disconnected_camera_does_not_make_requests_wait(self):
        worker = self.worker(state="reconnecting")
        with mock.patch.object(worker.frame_ready, "wait_for") as wait_for:
            self.assertIsNone(worker.get_frame())
        wait_for.assert_not_called()
        self.assertTrue(worker.viewing())


class CorrectedFrameTests(unittest.TestCase):
    def test_size_accounts_for_rotation(self):
        pair = FramePair(np.zeros((72, 64), np.uint8), np.zeros((36, 32), np.uint8))
        self.assertEqual(_CorrectedFrame(pair, FrameTransformer(), CameraCaptureSettings()).size, (64, 48))
        rotated = _CorrectedFrame(pair, FrameTransformer(), CameraCaptureSettings(rotation=90))
        self.assertEqual(rotated.size, (48, 64))
        self.assertEqual(rotated.get().shape[:2], (64, 48))


class DecoderChoiceTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict("os.environ", {"CAMERA_HW_DECODE": "auto"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_prefers_nvdec_then_cuda_and_honours_cpu(self):
        with mock.patch.object(camera_module, "nvdec_available", return_value=True), \
                mock.patch.object(camera_module, "cuda_decoding_available", return_value=True):
            self.assertEqual(camera_module.choose_hardware_decoder("ffmpeg"), "nvdec")
            with mock.patch.dict("os.environ", {"CAMERA_HW_DECODE": "cpu"}):
                self.assertIsNone(camera_module.choose_hardware_decoder("ffmpeg"))
        with mock.patch.object(camera_module, "nvdec_available", return_value=False), \
                mock.patch.object(camera_module, "cuda_decoding_available", return_value=True):
            self.assertEqual(camera_module.choose_hardware_decoder("ffmpeg"), "cuda")


if __name__ == "__main__":
    unittest.main()
