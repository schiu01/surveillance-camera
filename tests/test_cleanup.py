import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance.cleanup import cleanup_for_disk_space
from surveillance.database import EventDatabase


class DiskCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary_directory.name)
        self.database = EventDatabase(self.storage / "events.sqlite3")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def add_event(self, detected_at):
        video = self.storage / f"{detected_at}.mp4"
        thumbnail = self.storage / f"{detected_at}.jpg"
        video.write_bytes(b"video")
        thumbnail.write_bytes(b"thumbnail")
        self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at,
            "clip_start": detected_at,
            "clip_end": detected_at,
            "duration": 8.0,
            "video_path": video.name,
            "thumbnail_path": thumbnail.name,
            "persons": 0,
            "vehicles": 0,
            "animals": 0,
            "classes": {},
        })
        return video, thumbnail

    def test_prunes_oldest_events_from_ninety_to_seventy_percent(self):
        oldest = self.add_event("2026-10-20T12:00:00Z")
        newest = self.add_event("2026-10-25T12:00:00Z")
        usage = [
            SimpleNamespace(total=1000, used=900, free=100),
            SimpleNamespace(total=1000, used=850, free=150),
            SimpleNamespace(total=1000, used=700, free=300),
        ]

        with patch("surveillance.cleanup.shutil.disk_usage", side_effect=usage):
            removed_count = cleanup_for_disk_space(self.storage, self.database)

        self.assertEqual(removed_count, 2)
        self.assertFalse(oldest[0].exists())
        self.assertFalse(oldest[1].exists())
        self.assertFalse(newest[0].exists())
        self.assertFalse(newest[1].exists())
        self.assertEqual(self.database.list_dates(), [])

    def test_preserves_events_below_ninety_percent(self):
        event_paths = self.add_event("2026-10-20T12:00:00Z")
        usage = SimpleNamespace(total=1000, used=899, free=101)

        with patch("surveillance.cleanup.shutil.disk_usage", return_value=usage):
            removed_count = cleanup_for_disk_space(self.storage, self.database)

        self.assertEqual(removed_count, 0)
        self.assertTrue(event_paths[0].exists())
        self.assertTrue(event_paths[1].exists())
        self.assertEqual(len(self.database.list_events("2026-10-20")), 1)


if __name__ == "__main__":
    unittest.main()
