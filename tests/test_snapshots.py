import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from surveillance.snapshots import (
    SnapshotArchiver, find_snapshot, list_snapshots, oldest_snapshot_hour,
    remove_snapshot_hour, remove_snapshots_older_than, snapshot_coverage, snapshot_path,
    snapshot_storage_stats, validate_snapshot_settings,
)

BASE = datetime(2026, 11, 29, 10, 0, 0, tzinfo=timezone.utc).timestamp()


class SnapshotStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary_directory.name)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def write(self, camera_id, timestamp, size=100):
        path = snapshot_path(self.storage, camera_id, timestamp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return path

    def test_paths_are_utc_and_round_trip(self):
        path = snapshot_path(self.storage, "front", BASE + 3725)  # 11:02:05 UTC
        self.assertEqual(path.relative_to(self.storage).as_posix(), "snapshots/front/2026-11-29/11/110205.jpg")
        self.write("front", BASE + 3725)
        self.assertEqual(list_snapshots(self.storage, "front", BASE, BASE + 7200)[0][0], BASE + 3725)

    def test_find_prefers_the_latest_snapshot_at_or_before_the_time(self):
        for offset in (0, 15, 30, 3600 - 5):
            self.write("front", BASE + offset)
        self.assertEqual(find_snapshot(self.storage, "front", BASE + 20, 45)[0], BASE + 15)
        self.assertEqual(find_snapshot(self.storage, "front", BASE - 10, 45)[0], BASE)  # only later one
        # Works across an hour boundary.
        self.assertEqual(find_snapshot(self.storage, "front", BASE + 3600 + 10, 45)[0], BASE + 3595)
        self.assertIsNone(find_snapshot(self.storage, "front", BASE + 1800, 45))
        self.assertIsNone(find_snapshot(self.storage, "other", BASE, 45))

    def test_coverage_merges_close_snapshots_and_splits_on_gaps(self):
        for offset in (0, 15, 30, 45, 600, 615):
            self.write("front", BASE + offset)
        self.assertEqual(
            snapshot_coverage(self.storage, "front", BASE, BASE + 3600, max_gap=40),
            [[BASE, BASE + 45], [BASE + 600, BASE + 615]],
        )

    def test_retention_and_oldest_hour_removal(self):
        self.write("front", BASE, size=10)
        self.write("front", BASE + 30, size=10)
        self.write("drive", BASE + 3600, size=10)
        self.write("drive", BASE + 7200, size=10)
        oldest = oldest_snapshot_hour(self.storage)
        self.assertEqual(oldest[0], BASE)
        self.assertEqual(remove_snapshot_hour(oldest[1]), (2, 20))
        self.assertEqual(oldest_snapshot_hour(self.storage)[0], BASE + 3600)
        # Hours ending at or before the cutoff are removed; the newer hour stays.
        self.assertEqual(remove_snapshots_older_than(self.storage, BASE + 7200), (1, 10))
        self.assertEqual(snapshot_storage_stats(self.storage), {"files": 1, "bytes": 10, "average_bytes": 10})

    def test_settings_validation(self):
        self.assertEqual(validate_snapshot_settings({})["interval_seconds"], 15)
        for payload in (
            {"interval_seconds": 2}, {"interval_seconds": 15.5}, {"width": 1000},
            {"quality": 99}, {"retention_days": 0}, {"enabled": "yes"}, [],
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_snapshot_settings(payload)


class SnapshotArchiverTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary_directory.name)
        self.frame = np.zeros((1080, 1920, 3), dtype=np.uint8)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_saves_one_downscaled_snapshot_per_interval_slot(self):
        import cv2

        archiver = SnapshotArchiver(self.storage, {"interval_seconds": 15, "width": 640})
        self.assertTrue(archiver.maybe_capture("front", self.frame, BASE + 1))
        self.assertFalse(archiver.maybe_capture("front", self.frame, BASE + 14))  # same 15 s slot
        self.assertTrue(archiver.maybe_capture("front", self.frame, BASE + 15))
        self.assertTrue(archiver.maybe_capture("drive", self.frame, BASE + 2))  # cameras are independent
        archiver.shutdown()
        saved = list_snapshots(self.storage, "front", BASE, BASE + 60)
        self.assertEqual([timestamp for timestamp, _ in saved], [BASE + 1, BASE + 15])
        image = cv2.imread(str(saved[0][1]))
        self.assertEqual(image.shape, (360, 640, 3))

    def test_is_due_matches_maybe_capture_without_side_effects(self):
        archiver = SnapshotArchiver(self.storage, {"interval_seconds": 15})
        self.assertTrue(archiver.is_due("front", BASE + 1))
        self.assertTrue(archiver.is_due("front", BASE + 1))  # asking does not use the slot
        archiver.maybe_capture("front", self.frame, BASE + 1)
        self.assertFalse(archiver.is_due("front", BASE + 14))
        self.assertTrue(archiver.is_due("front", BASE + 15))
        archiver.update_settings({"enabled": False})
        self.assertFalse(archiver.is_due("front", BASE + 30))
        archiver.shutdown()

    def test_disabled_and_updated_settings(self):
        archiver = SnapshotArchiver(self.storage, {"enabled": False})
        self.assertFalse(archiver.maybe_capture("front", self.frame, time.time()))
        archiver.update_settings({"enabled": True, "interval_seconds": 5})
        self.assertTrue(archiver.maybe_capture("front", self.frame, time.time()))
        archiver.shutdown()


if __name__ == "__main__":
    unittest.main()
