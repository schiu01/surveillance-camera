import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from surveillance.cleanup import (
    CleanupAlreadyRunning, _CleanupLock, cleanup_for_disk_space, cleanup_running, run_cleanup,
    validate_cleanup_settings,
)
from surveillance.database import CLEANUP_HISTORY_LIMIT, EventDatabase


class DiskCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary_directory.name)
        self.database = EventDatabase(self.storage / "events.sqlite3")
        # Simulated disk: 1000 bytes; 500 used by other data plus 100 per recording video.
        self.base_used = 500

    def tearDown(self):
        self.temporary_directory.cleanup()

    def fake_disk_usage(self, _path):
        # Recording videos and timeline snapshots each count as 100 bytes.
        items = len(list(self.storage.glob("*.mp4"))) + len(list(self.storage.glob("snapshots/**/*.jpg")))
        used = self.base_used + 100 * items
        return SimpleNamespace(total=1000, used=used, free=1000 - used)

    def add_event(self, detected_at):
        video = self.storage / f"{detected_at.replace(':', '')}.mp4"
        thumbnail = self.storage / f"{detected_at.replace(':', '')}.jpg"
        video.write_bytes(b"v" * 100)
        thumbnail.write_bytes(b"t" * 10)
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

    def run(self, result=None):
        with patch("surveillance.cleanup.shutil.disk_usage", side_effect=self.fake_disk_usage):
            return super().run(result)

    def test_prunes_oldest_events_from_threshold_to_target_and_records_the_run(self):
        oldest = self.add_event("2026-10-20T12:00:00Z")
        middle = self.add_event("2026-10-21T12:00:00Z")
        newest = self.add_event("2026-10-25T12:00:00Z")
        self.base_used = 600  # 600 + 3 * 100 = 90%

        removed_count = cleanup_for_disk_space(self.storage, self.database)

        self.assertEqual(removed_count, 2)  # 90% -> 80% -> 70%
        for path in (*oldest, *middle):
            self.assertFalse(path.exists())
        self.assertTrue(newest[0].exists())
        run = self.database.list_cleanup_runs()[0]
        self.assertEqual(run["trigger"], "scheduled")
        self.assertEqual(run["status"], "completed")
        self.assertEqual(run["events_removed"], 2)
        self.assertEqual(run["files_removed"], 4)
        self.assertEqual(run["bytes_freed"], 220)
        self.assertEqual((run["used_bytes_before"], run["used_bytes_after"]), (900, 700))
        self.assertEqual((run["used_percent_before"], run["used_percent_after"]), (90.0, 70.0))
        self.assertIn("removed 2 oldest", run["reason"])

    def test_preserves_events_below_threshold_but_still_records_the_check(self):
        event_paths = self.add_event("2026-10-20T12:00:00Z")
        self.base_used = 700  # 80%

        self.assertEqual(cleanup_for_disk_space(self.storage, self.database), 0)

        self.assertTrue(event_paths[0].exists())
        run = self.database.list_cleanup_runs()[0]
        self.assertEqual((run["status"], run["events_removed"], run["files_removed"]), ("completed", 0, 0))
        self.assertIn("below the 90% start level", run["reason"])
        self.assertEqual(self.database.list_cleanup_runs(removals_only=True), [])

    def test_uses_configured_threshold_and_target(self):
        for day in range(20, 24):
            self.add_event(f"2026-10-{day}T12:00:00Z")
        self.base_used = 300  # 70%
        self.database.save_cleanup_settings(validate_cleanup_settings(
            {"enabled": True, "threshold_percent": 65, "target_percent": 50, "max_age_days": 0}
        ))

        run = run_cleanup(self.storage, self.database)

        self.assertEqual(run["events_removed"], 2)  # 70% -> 60% -> 50%
        self.assertEqual(run["used_percent_after"], 50.0)
        self.assertEqual((run["threshold_percent"], run["target_percent"]), (65.0, 50.0))

    def test_removes_recordings_older_than_max_age_even_below_threshold(self):
        now = datetime.now(timezone.utc)
        old = self.add_event((now - timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        recent = self.add_event((now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.base_used = 100
        self.database.save_cleanup_settings(validate_cleanup_settings(
            {"enabled": True, "threshold_percent": 90, "target_percent": 70, "max_age_days": 30}
        ))

        run = run_cleanup(self.storage, self.database)

        self.assertFalse(old[0].exists())
        self.assertTrue(recent[0].exists())
        self.assertEqual((run["events_removed"], run["files_removed"]), (1, 2))
        self.assertIn("older than 30 days", run["reason"])
        self.assertEqual((run["used_bytes_before"], run["used_bytes_after"]), (300, 200))

    def test_disabled_skips_scheduled_runs_but_manual_runs_still_clean(self):
        self.add_event("2026-10-20T12:00:00Z")
        self.base_used = 850  # 95%
        self.database.save_cleanup_settings({**validate_cleanup_settings({}), "enabled": False})

        scheduled = run_cleanup(self.storage, self.database, "scheduled")
        self.assertEqual((scheduled["status"], scheduled["events_removed"]), ("skipped", 0))
        self.assertIn("turned off", scheduled["reason"])

        manual = run_cleanup(self.storage, self.database, "manual")
        self.assertEqual((manual["status"], manual["trigger"], manual["events_removed"]), ("completed", "manual", 1))

    def test_reports_when_no_recordings_are_left(self):
        self.add_event("2026-10-20T12:00:00Z")
        self.base_used = 850  # 95%; removing the only recording leaves 85%

        run = run_cleanup(self.storage, self.database)

        self.assertEqual(run["events_removed"], 1)
        self.assertIn("No recordings left", run["reason"])

    def test_concurrent_runs_are_blocked(self):
        with _CleanupLock(self.storage):
            self.assertTrue(cleanup_running(self.storage))
            with self.assertRaises(CleanupAlreadyRunning):
                run_cleanup(self.storage, self.database, "manual")
            self.assertEqual(cleanup_for_disk_space(self.storage, self.database), 0)
        self.assertFalse(cleanup_running(self.storage))

    def test_history_is_bounded(self):
        self.base_used = 100
        run = run_cleanup(self.storage, self.database)
        for _ in range(CLEANUP_HISTORY_LIMIT + 5):
            self.database.record_cleanup_run(run)
        self.assertEqual(len(self.database.list_cleanup_runs(limit=10_000)), CLEANUP_HISTORY_LIMIT)

    def write_snapshot(self, timestamp):
        from surveillance.snapshots import snapshot_path

        path = snapshot_path(self.storage, "front", timestamp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"s" * 50)
        return path

    def test_removes_snapshots_past_retention_on_every_run(self):
        now = datetime.now(timezone.utc).timestamp()
        old = self.write_snapshot(now - 10 * 86400)
        recent = self.write_snapshot(now - 3600)
        self.base_used = 100
        self.database.save_cleanup_settings({**validate_cleanup_settings({}), "enabled": False})

        run = run_cleanup(self.storage, self.database, "scheduled")  # disabled, but retention still applies

        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertEqual((run["status"], run["snapshots_removed"], run["files_removed"]), ("skipped", 1, 1))
        self.assertIn("older than 7 days", run["reason"])

    def test_space_pressure_removes_whichever_is_older_first(self):
        now = datetime.now(timezone.utc)
        older_snapshot = self.write_snapshot(now.timestamp() - 3 * 86400)
        event = self.add_event((now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        newer_snapshot = self.write_snapshot(now.timestamp() - 86400)
        self.base_used = 600  # 600 + 3 items * 100 = 90%

        run = run_cleanup(self.storage, self.database)

        # 90% -> remove the 3-day-old snapshot hour (80%) -> remove the 2-day-old recording (70%).
        self.assertFalse(older_snapshot.exists())
        self.assertFalse(event[0].exists())
        self.assertTrue(newer_snapshot.exists())
        self.assertEqual((run["snapshots_removed"], run["events_removed"]), (1, 1))
        self.assertIn("and 1 snapshot(s)", run["reason"])

    def test_settings_validation(self):
        self.assertEqual(
            validate_cleanup_settings({}),
            {"enabled": True, "threshold_percent": 90.0, "target_percent": 70.0, "max_age_days": 0},
        )
        for payload in (
            {"threshold_percent": 40},
            {"threshold_percent": 100},
            {"threshold_percent": 80, "target_percent": 78},
            {"target_percent": 5},
            {"max_age_days": -1},
            {"max_age_days": 1.5},
            {"enabled": "yes"},
            {"threshold_percent": True},
            "not-an-object",
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_cleanup_settings(payload)


if __name__ == "__main__":
    unittest.main()
