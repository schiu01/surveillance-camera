import unittest
from datetime import datetime

import numpy as np

from surveillance.capture_policy import (
    ActivitySchedule, CameraCaptureSettings, FrameTransformer, TimeWindow,
    default_capture_settings, orientation_preview, validate_capture_settings,
)

# 2026-11-16 is a Monday (weekday 0).
MONDAY = datetime(2026, 11, 16)


def at(day_offset: int, hour: int, minute: int = 0) -> datetime:
    return MONDAY.replace(day=16 + day_offset, hour=hour, minute=minute)


class TimeWindowTests(unittest.TestCase):
    def test_same_day_window_includes_start_and_excludes_end(self):
        window = TimeWindow(9 * 60, 17 * 60, frozenset({0}))
        self.assertTrue(window.contains(at(0, 9)))
        self.assertTrue(window.contains(at(0, 16, 59)))
        self.assertFalse(window.contains(at(0, 17)))
        self.assertFalse(window.contains(at(0, 8, 59)))
        self.assertFalse(window.contains(at(1, 12)))

    def test_overnight_window_belongs_to_the_day_it_starts(self):
        window = TimeWindow(22 * 60, 6 * 60, frozenset({4}))  # Friday night
        self.assertTrue(window.contains(at(4, 23)))
        self.assertTrue(window.contains(at(5, 5, 59)))  # early Saturday
        self.assertFalse(window.contains(at(5, 6)))
        self.assertFalse(window.contains(at(4, 5)))  # early Friday belongs to Thursday
        self.assertFalse(window.contains(at(5, 23)))

    def test_equal_start_and_end_cover_the_whole_day(self):
        window = TimeWindow(0, 0, frozenset({2}))
        self.assertTrue(window.contains(at(2, 0)))
        self.assertTrue(window.contains(at(2, 23, 59)))
        self.assertFalse(window.contains(at(3, 0)))


class ActivityScheduleTests(unittest.TestCase):
    def test_modes(self):
        nights = (TimeWindow(22 * 60, 6 * 60, frozenset(range(7))),)
        self.assertTrue(ActivitySchedule("always").is_active(at(0, 12)))
        self.assertFalse(ActivitySchedule("off").is_active(at(0, 12)))
        active_at_night = ActivitySchedule("active_during", nights)
        self.assertTrue(active_at_night.is_active(at(0, 23)))
        self.assertFalse(active_at_night.is_active(at(0, 12)))
        off_at_night = ActivitySchedule("inactive_during", nights)
        self.assertFalse(off_at_night.is_active(at(0, 23)))
        self.assertTrue(off_at_night.is_active(at(0, 12)))

    def test_settings_round_trip_from_stored_values(self):
        stored = validate_capture_settings({
            "rotation": 180,
            "straighten": 2.5,
            "recording": {"mode": "inactive_during", "windows": [
                {"start": "08:00", "end": "18:00", "days": [0, 1, 2, 3, 4]},
            ]},
            "motion": {"mode": "off"},
        })
        settings = CameraCaptureSettings.from_dict(stored)
        self.assertEqual(settings.rotation, 180)
        self.assertEqual(settings.straighten, 2.5)
        self.assertFalse(settings.recording.is_active(at(0, 9)))
        self.assertTrue(settings.recording.is_active(at(5, 9)))
        self.assertFalse(settings.motion.is_active(at(0, 9)))

    def test_missing_or_corrupt_stored_values_fall_back_to_defaults(self):
        self.assertEqual(CameraCaptureSettings.from_dict(None), CameraCaptureSettings())
        self.assertEqual(
            CameraCaptureSettings.from_dict({"recording": {"mode": "active_during", "windows": [{"start": "bad"}]}}),
            CameraCaptureSettings(),
        )


class ValidationTests(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(validate_capture_settings(None), default_capture_settings())
        self.assertEqual(validate_capture_settings({}), default_capture_settings())

    def test_normalizes_days_and_drops_windows_order_preserved(self):
        result = validate_capture_settings({"recording": {"mode": "active_during", "windows": [
            {"start": "22:00", "end": "06:00", "days": [6, 0, 0]},
        ]}})
        self.assertEqual(result["recording"]["windows"], [{"start": "22:00", "end": "06:00", "days": [0, 6]}])

    def test_rejects_invalid_values(self):
        invalid = [
            {"rotation": 45},
            {"rotation": True},
            {"straighten": 46},
            {"straighten": "1"},
            {"recording": {"mode": "sometimes"}},
            {"recording": {"mode": "active_during", "windows": []}},
            {"motion": {"mode": "active_during", "windows": [{"start": "24:00", "end": "06:00", "days": [0]}]}},
            {"motion": {"mode": "active_during", "windows": [{"start": "7:00", "end": "08:00", "days": [0]}]}},
            {"motion": {"mode": "active_during", "windows": [{"start": "07:00", "end": "08:00", "days": []}]}},
            {"motion": {"mode": "active_during", "windows": [{"start": "07:00", "end": "08:00", "days": [7]}]}},
            "not-an-object",
        ]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_capture_settings(payload)


class FrameTransformerTests(unittest.TestCase):
    def setUp(self):
        self.frame = np.zeros((40, 80, 3), dtype=np.uint8)
        self.frame[:10, :20] = (0, 0, 255)  # red block in the top-left corner

    def test_quarter_turns_change_shape_and_move_content(self):
        transformer = FrameTransformer()
        clockwise = transformer.apply(self.frame, CameraCaptureSettings(rotation=90))
        self.assertEqual(clockwise.shape, (80, 40, 3))
        self.assertEqual(tuple(clockwise[2, 37]), (0, 0, 255))  # now top-right
        upside_down = transformer.apply(self.frame, CameraCaptureSettings(rotation=180))
        self.assertEqual(upside_down.shape, (40, 80, 3))
        self.assertEqual(tuple(upside_down[37, 77]), (0, 0, 255))  # now bottom-right
        counter = transformer.apply(self.frame, CameraCaptureSettings(rotation=270))
        self.assertEqual(tuple(counter[77, 2]), (0, 0, 255))  # now bottom-left

    def test_straighten_rotates_without_zooming(self):
        frame = np.full((90, 160, 3), 200, dtype=np.uint8)
        frame[43:47, 118:122] = (0, 0, 255)  # red marker 40 px right of centre
        result = FrameTransformer().apply(frame, CameraCaptureSettings(straighten=90 / 2))
        self.assertEqual(result.shape, frame.shape)
        # 45° counter-clockwise at scale 1: the marker stays 40 px from the centre (no zoom).
        red = np.argwhere((result[:, :, 2] > 150) & (result[:, :, 1] < 100))
        distance = np.hypot(*(red.mean(axis=0) - (45, 80)))
        self.assertAlmostEqual(distance, 40, delta=2)
        # Corners left uncovered by the rotation are black, not stretched picture.
        for y, x in ((0, 0), (0, 159), (89, 0), (89, 159)):
            self.assertLess(int(result[y, x].max()), 30)


class OrientationPreviewTests(unittest.TestCase):
    def test_preview_is_downscaled_and_rotated(self):
        import cv2

        frame = np.zeros((2160, 3840, 3), dtype=np.uint8)
        jpeg = orientation_preview(frame, CameraCaptureSettings(rotation=270))
        decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape, (960, 540, 3))


if __name__ == "__main__":
    unittest.main()
