import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance import health


class FakeRecorder:
    def __init__(self, **values):
        self.values = {
            "clips_saved": 0, "clips_failed": 0, "last_saved_at": None,
            "last_failure_at": None, "last_failure": None, "last_encoder": None,
        }
        self.values.update(values)

    def health(self):
        return dict(self.values)


class FakeSegments:
    def __init__(self, **values):
        self.values = {
            "enabled": True, "running": True, "video_codec": "h264", "width": 1920, "height": 1080,
            "audio_codec": "aac", "keyframe_interval": 2.0, "last_segment_at": time.time(),
            "last_error": None, "restarts": 0,
        }
        self.values.update(values)

    def status(self):
        return dict(self.values)


class FakeWorker:
    def __init__(self, recorder, last_frame=None, segments=None):
        self.recorder = recorder
        self.last_frame = last_frame
        self.camera = SimpleNamespace(name="Front Door")
        self.segments = segments or FakeSegments()

    def get_status(self):
        return {"state": "connected", "last_error": None, "last_frame": self.last_frame}


class RecordingCheckTests(unittest.TestCase):
    def check(self, recorder=None, **segment_values):
        worker = FakeWorker(recorder or FakeRecorder(), segments=FakeSegments(**segment_values))
        return health.check_recording(SimpleNamespace(workers={"front": worker}))

    def test_ok_when_buffer_runs_and_clips_save(self):
        check = self.check(FakeRecorder(clips_saved=3, last_saved_at=time.time()))
        self.assertEqual(check["status"], "ok")
        self.assertIn("H264, 1920×1080, audio aac, keyframe every 2.0s",
                      [detail["value"] for detail in check["details"]])

    def test_error_when_latest_clip_failed(self):
        recorder = FakeRecorder(clips_failed=2, last_saved_at=100.0, last_failure_at=200.0,
                                last_failure="No buffered video.")
        check = self.check(recorder)
        self.assertEqual(check["status"], "error")
        self.assertIn("front", check["summary"])

    def test_error_when_buffer_cannot_reach_camera(self):
        check = self.check(running=False, last_error="Connection refused")
        self.assertEqual(check["status"], "error")
        self.assertIn("Front Door", check["summary"])

    def test_starting_and_paused_buffers_are_not_errors(self):
        self.assertEqual(self.check(running=False)["status"], "ok")
        self.assertEqual(self.check(enabled=False, running=False)["status"], "ok")

    def test_hevc_and_long_keyframe_interval_are_flagged_in_details(self):
        check = self.check(video_codec="hevc", keyframe_interval=22.0)
        self.assertEqual(check["status"], "ok")
        flagged = [detail["label"] for detail in check["details"] if detail["status"] == "warning"]
        self.assertEqual(flagged, ["Front Door: H.265 clips", "Front Door: keyframe interval"])

    def test_no_cameras_is_informational(self):
        self.assertEqual(health.check_recording(SimpleNamespace(workers={}))["status"], "info")

    def overlay_check(self, **values):
        overlay = {"enabled": True, "output_width": 2560, "processed": 4, "failed": 0, "last_error": None,
                   "last_finished_at": None, "seconds_per_clip_second": 1.2, "pending": 2}
        overlay.update(values)
        worker = FakeWorker(FakeRecorder())
        service = SimpleNamespace(workers={"front": worker}, annotator=SimpleNamespace(status=lambda: overlay))
        return health.check_recording(service)

    def test_overlay_progress_is_reported(self):
        check = self.overlay_check()
        self.assertEqual(check["status"], "ok")
        values = {detail["label"]: detail["value"] for detail in check["details"]}
        self.assertIn("2 waiting", values["Detection boxes in clips"])

    def test_large_overlay_backlog_is_a_warning(self):
        check = self.overlay_check(pending=health.OVERLAY_BACKLOG_WARNING + 1)
        self.assertEqual(check["status"], "warning")

    def test_failed_overlays_are_flagged(self):
        check = self.overlay_check(failed=1, last_error="Event 7: Decoding failed")
        flagged = [detail for detail in check["details"] if detail["label"] == "Clips left without boxes"]
        self.assertEqual(flagged[0]["status"], "warning")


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
