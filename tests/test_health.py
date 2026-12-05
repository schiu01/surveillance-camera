import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance import health
from surveillance.recorder import VideoEncoder


class FakeRecorder:
    def __init__(self, **values):
        self.values = {
            "clips_saved": 0, "clips_failed": 0, "last_saved_at": None,
            "last_failure_at": None, "last_failure": None, "last_encoder": None,
        }
        self.values.update(values)

    def health(self):
        return dict(self.values)


class FakeWorker:
    def __init__(self, recorder, last_frame=None):
        self.recorder = recorder
        self.last_frame = last_frame

    def get_status(self):
        return {"state": "connected", "last_error": None, "last_frame": self.last_frame}


NVENC = VideoEncoder("/usr/local/bin/ffmpeg", "h264_nvenc")
X264 = VideoEncoder("/usr/bin/ffmpeg", "libx264")


class EncodingCheckTests(unittest.TestCase):
    def service(self, encoders, recorder):
        return SimpleNamespace(video_encoders=encoders, workers={"front": FakeWorker(recorder)})

    def test_ok_when_preferred_encoder_saves_clips(self):
        recorder = FakeRecorder(clips_saved=3, last_saved_at=time.time(), last_encoder="h264_nvenc (/usr/local/bin/ffmpeg)")
        check = health.check_encoding(self.service((NVENC, X264), recorder))
        self.assertEqual(check["status"], "ok")

    def test_error_when_latest_clip_failed(self):
        recorder = FakeRecorder(clips_failed=2, last_saved_at=100.0, last_failure_at=200.0, last_failure="FFmpeg exited with status 171")
        check = health.check_encoding(self.service((NVENC,), recorder))
        self.assertEqual(check["status"], "error")
        self.assertIn("front", check["summary"])

    def test_warning_when_fallback_encoder_was_used(self):
        recorder = FakeRecorder(clips_saved=1, last_saved_at=time.time(), last_encoder="libx264 (/usr/bin/ffmpeg)")
        check = health.check_encoding(self.service((NVENC, X264), recorder))
        self.assertEqual(check["status"], "warning")

    def test_warning_when_gpu_encoder_is_unavailable_on_a_gpu_machine(self):
        with patch("surveillance.health._probe_gpu", return_value={"installed": True}):
            check = health.check_encoding(self.service((X264,), FakeRecorder()))
        self.assertEqual(check["status"], "warning")


class GpuCheckTests(unittest.TestCase):
    def test_driver_mismatch_says_to_reboot(self):
        probe = {"installed": True, "available": False, "kernel_module": "580.178.04",
                 "error": "Failed to initialize NVML: Driver/library version mismatch"}
        with patch("surveillance.health._probe_gpu", return_value=probe):
            check = health.check_gpu()
        self.assertEqual(check["status"], "error")
        self.assertIn("reboot", check["summary"].lower())

    def test_working_gpu_is_ok(self):
        probe = {"installed": True, "available": True, "kernel_module": "580.196.07", "error": None, "gpus": [{
            "name": "GTX 1070", "driver_version": "580.196.07", "utilization_percent": "12",
            "memory_used_mib": "900", "memory_total_mib": "8192", "temperature_c": "50",
        }]}
        with patch("surveillance.health._probe_gpu", return_value=probe):
            self.assertEqual(health.check_gpu()["status"], "ok")


class DetectionCheckTests(unittest.TestCase):
    def test_cpu_detection_is_a_warning_with_reason(self):
        detector = SimpleNamespace(status=lambda: {
            "device": "cpu", "using_gpu": False, "gpu_name": None, "cpu_reason": "No CUDA.",
            "inference_count": 5, "last_inference_at": None, "average_inference_ms": 120.0,
        })
        check = health.check_detection(SimpleNamespace(detector=detector))
        self.assertEqual(check["status"], "warning")
        self.assertIn("No CUDA.", [detail["value"] for detail in check["details"]])

    def test_no_service_is_informational(self):
        self.assertEqual(health.check_detection(None)["status"], "info")


class CameraCheckTests(unittest.TestCase):
    def test_disconnected_camera_is_reported(self):
        service = SimpleNamespace(
            camera_list=lambda: [
                {"id": "a", "name": "A", "state": "connected", "last_error": None},
                {"id": "b", "name": "B", "state": "disconnected", "last_error": "Unable to open the RTSP stream."},
            ],
            workers={},
        )
        database = SimpleNamespace(latest_event_times=lambda: {})
        check = health.check_cameras(service, database)
        self.assertEqual(check["status"], "warning")
        self.assertIn("B", check["summary"])


class CollectHealthTests(unittest.TestCase):
    def test_overall_status_is_worst_check_and_survives_failing_checks(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch("surveillance.health._probe_gpu", return_value={"installed": False}), \
                patch("surveillance.health.check_cameras", side_effect=RuntimeError("boom")):
            database = SimpleNamespace(
                load_cleanup_settings=lambda: {"threshold_percent": 90, "enabled": True},
                list_cleanup_runs=lambda limit: [],
                load_configuration=lambda: {},
            )
            report = health.collect_health(SimpleNamespace(storage_dir=Path(directory)), database, None)
        self.assertEqual(report["status"], "error")
        self.assertTrue(any("boom" in check["summary"] for check in report["checks"]))


if __name__ == "__main__":
    unittest.main()
