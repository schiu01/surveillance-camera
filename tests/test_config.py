import json
import os
import unittest
from unittest.mock import patch

from surveillance.config import Settings


class CameraConfigTests(unittest.TestCase):
    def test_builds_encoded_rtsp_url_from_camera_settings(self):
        values = {
            "CAMERAS_JSON": json.dumps([{
                "id": "entry-1",
                "host": "192.0.2.10",
                "username": "cam user",
                "password": "p@ss/word",
                "path": "/h264Preview_01_main",
            }]),
            "SURVEILLANCE_STORAGE": "/tmp/watchtower-test",
        }
        with patch.dict(os.environ, values, clear=False):
            settings = Settings.from_env()
        self.assertEqual(
            settings.cameras[0].rtsp_url,
            "rtsp://cam%20user:p%40ss%2Fword@192.0.2.10:554/h264Preview_01_main",
        )

    def test_rejects_duplicate_camera_ids(self):
        cameras = [
            {"id": "same", "host": "192.0.2.10", "path": "/main"},
            {"id": "same", "host": "192.0.2.11", "path": "/main"},
        ]
        with patch.dict(os.environ, {"CAMERAS_JSON": json.dumps(cameras)}, clear=False):
            with self.assertRaisesRegex(ValueError, "Duplicate camera id"):
                Settings.from_env()

    def test_yolo_confidence_defaults_to_seventy_five_percent(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.yolo_confidence, 0.75)

    def test_event_recording_defaults_and_maximum_duration(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.event_absence_seconds, 3)
        self.assertEqual(settings.event_max_seconds, 25)

        with patch.dict(os.environ, {"EVENT_MAX_SECONDS": "40"}, clear=False):
            self.assertEqual(Settings.from_env().event_max_seconds, 25)

        with patch.dict(os.environ, {"EVENT_ABSENCE_SECONDS": "1"}, clear=False):
            self.assertEqual(Settings.from_env().event_absence_seconds, 3)

    def test_yolo_confidence_is_configurable_and_validated(self):
        with patch.dict(os.environ, {"YOLO_CONFIDENCE": "0.82"}, clear=False):
            self.assertEqual(Settings.from_env().yolo_confidence, 0.82)

        for invalid_value in ("-0.1", "1.1", "invalid"):
            with self.subTest(value=invalid_value), patch.dict(
                os.environ, {"YOLO_CONFIDENCE": invalid_value}, clear=False
            ):
                with self.assertRaises(ValueError):
                    Settings.from_env()


if __name__ == "__main__":
    unittest.main()
