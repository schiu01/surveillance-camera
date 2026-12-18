import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from surveillance.database import EventDatabase
from surveillance.time_utils import server_timezone_name


def local_datetime(timestamp: str) -> datetime:
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone()


class EventDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = EventDatabase(Path(self.temporary_directory.name) / "events.sqlite3")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def add_event(self, detected_at, *, persons=0, vehicles=0, animals=0):
        return self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at,
            "clip_start": detected_at,
            "clip_end": detected_at,
            "duration": 8.0,
            "video_path": f"{detected_at}.mp4",
            "thumbnail_path": f"{detected_at}.jpg",
            "persons": persons,
            "vehicles": vehicles,
            "animals": animals,
            "classes": {},
        })

    def test_overlay_queue_returns_pending_clips_oldest_first(self):
        first = self.add_event("2026-12-18T13:00:00Z")
        self.database.set_overlay_state(first, "pending")
        second = self.add_event("2026-12-18T13:01:00Z")
        self.database.set_overlay_state(second, "pending")
        self.add_event("2026-12-18T13:02:00Z")  # already done
        self.assertEqual(self.database.next_pending_overlay()["id"], first)
        self.database.set_overlay_state(first, "done")
        self.database.set_overlay_state(second, "failed")
        self.assertIsNone(self.database.next_pending_overlay())
        self.assertEqual(self.database.overlay_counts(), {"pending": 0, "failed": 1})

    def test_new_events_can_start_pending_and_lists_show_the_state(self):
        self.database.add_event({
            "camera_id": "front", "camera_name": "Front Door", "detected_at": "2026-12-18T13:00:00Z",
            "clip_start": "2026-12-18T12:59:57Z", "clip_end": "2026-12-18T13:00:05Z", "duration": 8.0,
            "video_path": "p.mp4", "thumbnail_path": "p.jpg", "persons": 1, "vehicles": 0,
            "animals": 0, "classes": {}, "overlay_state": "pending",
        })
        self.add_event("2026-12-18T13:05:00Z")
        events = self.database.list_events(local_datetime("2026-12-18T13:00:00Z").date().isoformat(), 10)
        self.assertEqual({e["detected_at"]: e["overlay_state"] for e in events},
                         {"2026-12-18T13:05:00Z": "done", "2026-12-18T13:00:00Z": "pending"})

    def test_existing_databases_gain_the_overlay_column_as_done(self):
        path = Path(self.temporary_directory.name) / "legacy-overlay.sqlite3"
        with sqlite3.connect(path) as connection:
            connection.execute(
                "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, camera_id TEXT NOT NULL, "
                "camera_name TEXT NOT NULL, detected_at TEXT NOT NULL, clip_start TEXT NOT NULL, "
                "clip_end TEXT NOT NULL, duration REAL NOT NULL, video_path TEXT NOT NULL UNIQUE, "
                "thumbnail_path TEXT NOT NULL, persons INTEGER NOT NULL DEFAULT 0, "
                "vehicles INTEGER NOT NULL DEFAULT 0, animals INTEGER NOT NULL DEFAULT 0, "
                "classes_json TEXT NOT NULL DEFAULT '{}')"
            )
            connection.execute(
                "INSERT INTO events (camera_id, camera_name, detected_at, clip_start, clip_end, duration, "
                "video_path, thumbnail_path) VALUES ('front', 'Front', '2026-12-01T00:00:00Z', "
                "'2026-12-01T00:00:00Z', '2026-12-01T00:00:08Z', 8, 'old.mp4', 'old.jpg')"
            )
        migrated = EventDatabase(path)
        self.assertEqual(migrated.get_event(1)["overlay_state"], "done")
        self.assertIsNone(migrated.next_pending_overlay())

    def test_configuration_initialization_and_password_preservation(self):
        defaults = {
            "model_path": "yolov8n.pt",
            "yolo_confidence": 0.75,
            "capture_fps": 8,
            "inference_interval": 0.5,
            "motion_threshold": 0.015,
            "event_max_seconds": 25,
            "event_absence_seconds": 3,
            "audio_enabled": True,
            "ffmpeg_path": "ffmpeg",
        }
        camera = {
            "id": "front",
            "name": "Front Door",
            "host": "192.0.2.10",
            "port": 554,
            "username": "camera-user",
            "password": "camera-secret",
            "path": "/stream",
        }
        self.database.initialize_configuration(defaults, [camera])
        self.database.initialize_configuration(
            {"model_path": "ignored-once-initialized"}, []
        )
        loaded = self.database.load_configuration()

        self.assertEqual(loaded["settings"], defaults)
        self.assertEqual(loaded["cameras"], [camera])
        self.assertEqual(
            loaded["notification_schedule"],
            {
                "timezone": "local",
                "hours_by_weekday": {
                    str(day): list(range(24))
                    for day in range(7)
                },
            },
        )

        updated_camera = {**camera, "name": "Front Entry", "password": ""}
        self.database.save_configuration(
            {**defaults, "capture_fps": 10}, [updated_camera]
        )
        updated = self.database.load_configuration()

        self.assertEqual(updated["settings"]["capture_fps"], 10)
        self.assertEqual(updated["cameras"][0]["name"], "Front Entry")
        self.assertEqual(updated["cameras"][0]["password"], "camera-secret")
        schedule = {
            "timezone": "local",
            "hours_by_weekday": {
                str(day): ([1, 2, 20] if day == 0 else [])
                for day in range(7)
            },
        }
        self.database.save_configuration(
            {**defaults, "capture_fps": 10},
            [updated_camera],
            notification_schedule=schedule,
        )
        self.assertEqual(
            self.database.load_configuration()["notification_schedule"], schedule
        )

    def test_existing_camera_configuration_gets_default_notification_preferences(self):
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO app_settings(key, value) VALUES ('model_path', '\"model.pt\"')"
            )
            connection.execute(
                """
                INSERT INTO camera_configs (
                    id, name, host, port, username, password, path
                ) VALUES ('front', 'Front Door', '192.0.2.10', 554, '', '', '/stream')
                """
            )

        self.database.initialize_configuration({}, [])

        self.assertEqual(
            self.database.load_configuration()["camera_notification_preferences"],
            [{
                "camera_id": "front",
                "notify_person": 0,
                "notify_vehicle": 0,
                "record_animal": 1,
                "notify_towards_camera": 0,
                "notify_lower_right": 0,
                "towards_camera_y": 0.7,
                "hot_zone_x1": 0.0,
                "hot_zone_y1": 0.7,
                "hot_zone_x2": 1.0,
                "hot_zone_y2": 1.0,
            }],
        )

    def test_animal_recording_preference_is_saved_and_defaults_enabled(self):
        settings = {"model_path": "yolov8n.pt"}
        camera = {
            "id": "front",
            "name": "Front Door",
            "host": "192.0.2.10",
            "port": 554,
            "username": "",
            "password": "",
            "path": "/stream",
        }
        self.database.save_configuration(
            settings, [camera],
            camera_notification_preferences=[{
                "camera_id": "front",
                "record_animal": False,
            }],
        )

        preferences = self.database.load_configuration()[
            "camera_notification_preferences"
        ][0]
        self.assertEqual(preferences["record_animal"], 0)

        self.database.save_configuration(settings, [camera])
        preferences = self.database.load_configuration()[
            "camera_notification_preferences"
        ][0]
        self.assertEqual(preferences["record_animal"], 0)

    def test_existing_notification_preference_table_is_migrated(self):
        legacy_path = Path(self.temporary_directory.name) / "legacy.sqlite3"
        with sqlite3.connect(legacy_path) as connection:
            connection.execute(
                """
                CREATE TABLE camera_notification_preferences (
                    camera_id TEXT PRIMARY KEY,
                    notify_person INTEGER NOT NULL DEFAULT 0,
                    notify_vehicle INTEGER NOT NULL DEFAULT 0,
                    notify_towards_camera INTEGER NOT NULL DEFAULT 0,
                    notify_lower_right INTEGER NOT NULL DEFAULT 0,
                    towards_camera_y REAL NOT NULL DEFAULT 0.7
                )
                """
            )
            connection.execute(
                "INSERT INTO camera_notification_preferences(camera_id, towards_camera_y) "
                "VALUES ('front', 0.82)"
            )

        migrated_database = EventDatabase(legacy_path)

        self.assertEqual(
            migrated_database.load_configuration()[
                "camera_notification_preferences"
            ][0]["record_animal"],
            1,
        )
        migrated_preferences = migrated_database.load_configuration()[
            "camera_notification_preferences"
        ][0]
        self.assertEqual(migrated_preferences["hot_zone_x1"], 0.0)
        self.assertEqual(migrated_preferences["hot_zone_y1"], 0.82)
        self.assertEqual(migrated_preferences["hot_zone_x2"], 1.0)
        self.assertEqual(migrated_preferences["hot_zone_y2"], 1.0)

    def test_date_rollup_counts_videos_by_detected_category(self):
        self.add_event("2026-10-30T12:00:00Z", persons=1, animals=2)
        self.add_event("2026-10-30T13:00:00Z", vehicles=1)

        self.assertEqual(self.database.list_dates(), [{
            "date": "2026-10-30",
            "videos": 2,
            "persons": 1,
            "vehicles": 1,
            "other": 1,
        }])
        self.assertEqual(len(self.database.list_events("2026-10-30")), 2)

    def test_event_lists_only_successful_alerts_within_the_clip(self):
        self.add_event(
            "2026-10-30T12:00:00Z",
            persons=1,
        )
        self.assertEqual(
            self.database.list_events("2026-10-30")[0]["alert_channels"], []
        )
        self.database.add_notification_delivery(
            "front",
            "2026-10-30T12:00:00Z",
            "whatsapp",
            "person",
            "hot_zone",
        )
        self.database.add_notification_delivery(
            "front",
            "2026-10-30T12:00:00Z",
            "email",
            "person",
            "hot_zone",
        )
        self.database.add_notification_delivery(
            "front",
            "2026-10-30T12:00:01Z",
            "email",
            "person",
            "hot_zone",
        )

        event = self.database.list_events("2026-10-30")[0]

        self.assertEqual(event["alert_channels"], ["email", "whatsapp"])

    def test_event_just_after_utc_midnight_uses_server_local_date(self):
        timestamp = "2026-11-01T00:10:00Z"
        local_time = local_datetime(timestamp)
        event_id = self.add_event(timestamp, persons=1)

        dates = self.database.list_dates()
        self.assertEqual(dates[0]["date"], local_time.date().isoformat())
        self.assertEqual(
            [event["id"] for event in self.database.list_events(
                local_time.date().isoformat()
            )],
            [event_id],
        )
        self.assertEqual(
            self.database.analytics_day_activity(
                local_time.date().isoformat()
            )["person_bins"][local_time.hour * 2],
            1,
        )

    def test_existing_utc_analytics_snapshots_are_rebuilt_in_local_timezone(self):
        timestamp = (
            datetime.now(timezone.utc).replace(hour=0, minute=10, second=0, microsecond=0)
            - timedelta(days=1)
        )
        event_id = self.add_event(timestamp.isoformat(), persons=1)
        old_day = timestamp.date().isoformat()
        other_timezone = "America/Toronto" if server_timezone_name() == "UTC" else "UTC"
        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO analytics_snapshot_days(day, generated_at) VALUES (?, ?)",
                (old_day, timestamp.isoformat()),
            )
            connection.execute(
                """
                INSERT INTO analytics_daily (
                    day, camera_id, camera_name, videos, persons, vehicles,
                    animals, average_duration, hourly_json
                ) VALUES (?, 'front', 'Front Door', 99, 99, 0, 0, 8, '[]')
                """,
                (old_day,),
            )
            connection.execute(
                "INSERT INTO app_settings(key, value) VALUES ('analytics_timezone', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(other_timezone),),
            )

        migrated = EventDatabase(self.database.path)
        local_day = local_datetime(timestamp.isoformat()).date().isoformat()
        with migrated.connect() as connection:
            rows = connection.execute(
                "SELECT day, videos FROM analytics_daily"
            ).fetchall()
        self.assertEqual([(row["day"], row["videos"]) for row in rows], [(local_day, 1)])
        self.assertEqual(
            [event["id"] for event in migrated.list_events(local_day)],
            [event_id],
        )

    def test_removes_and_returns_oldest_event_with_media_paths(self):
        self.add_event("2026-10-20T12:00:00Z")
        self.add_event("2026-10-25T00:00:00Z")
        removed = self.database.remove_oldest_event()

        self.assertEqual(removed["detected_at"], "2026-10-20T12:00:00Z")
        self.assertEqual(removed["video_path"], "2026-10-20T12:00:00Z.mp4")
        event_day = local_datetime("2026-10-25T00:00:00Z").date().isoformat()
        self.assertEqual(len(self.database.list_events(event_day)), 1)

    def test_analytics_recordings_include_purged_history_and_live_events(self):
        live_id = self.add_event("2026-10-20T12:15:00Z", persons=1)
        removed_id = self.add_event("2026-10-20T12:45:00Z", vehicles=1)
        self.database.remove_oldest_event()

        recordings = self.database.analytics_recordings(
            from_time="2026-10-20T12:00:00+00:00",
            to_time="2026-10-20T13:00:00+00:00",
        )

        self.assertEqual([item["id"] for item in recordings], [removed_id, live_id])
        self.assertEqual([item["active"] for item in recordings], [1, 0])
        self.assertEqual(recordings[0]["vehicles"], 1)

    def test_analytics_recordings_filter_hour_category_and_camera(self):
        matching_id = self.add_event(
            "2026-10-20T12:15:00Z", persons=1
        )
        self.add_event("2026-10-20T13:15:00Z", persons=1)
        self.add_event("2026-10-20T12:30:00Z", vehicles=1)

        local_time = local_datetime("2026-10-20T12:15:00Z")
        recordings = self.database.analytics_recordings(
            from_date=local_time.date().isoformat(),
            to_date=local_time.date().isoformat(),
            hour=local_time.hour,
            camera_id="front",
            categories=("persons",),
        )

        self.assertEqual([item["id"] for item in recordings], [matching_id])

    def test_analytics_day_activity_keeps_half_hour_category_bins_after_purge(self):
        self.add_event("2026-10-20T12:15:00Z", persons=1)
        self.add_event("2026-10-20T12:45:00Z", vehicles=1)
        self.database.remove_oldest_event()

        local_person_time = local_datetime("2026-10-20T12:15:00Z")
        local_vehicle_time = local_datetime("2026-10-20T12:45:00Z")
        activity = self.database.analytics_day_activity(
            local_person_time.date().isoformat(), "front"
        )

        self.assertEqual(len(activity["bins"]), 48)
        self.assertEqual(
            activity["bins"][local_person_time.hour * 2:local_vehicle_time.hour * 2 + 2],
            [1, 1],
        )
        self.assertEqual(activity["person_bins"][local_person_time.hour * 2], 1)
        self.assertEqual(activity["vehicle_bins"][local_vehicle_time.hour * 2 + 1], 1)

    def test_removing_oldest_event_returns_none_when_empty(self):
        self.assertIsNone(self.database.remove_oldest_event())

    def test_lists_events_in_cursor_pages_without_duplicates(self):
        for hour in range(5):
            self.add_event(f"2026-10-30T12:0{hour}:00Z")

        first_page = self.database.list_events("2026-10-30", limit=2)
        next_page = self.database.list_events(
            "2026-10-30",
            limit=2,
            before=(first_page[-1]["detected_at"], first_page[-1]["id"]),
        )

        self.assertEqual(len(first_page), 2)
        self.assertEqual(len(next_page), 2)
        self.assertTrue(
            set(event["id"] for event in first_page).isdisjoint(
                event["id"] for event in next_page
            )
        )
        self.assertEqual(self.database.count_events("2026-10-30"), 5)

    def test_category_filter_searches_matches_across_all_pages(self):
        for minute in range(30):
            self.add_event(
                f"2026-10-30T12:{minute:02}:00Z",
                persons=1 if minute < 5 else 0,
            )

        page = self.database.list_events(
            "2026-10-30", limit=24, categories=("persons",)
        )

        self.assertEqual(len(page), 5)
        self.assertTrue(all(event["persons"] > 0 for event in page))
        self.assertEqual(
            self.database.count_events("2026-10-30", ("persons",)), 5
        )

    def test_time_range_filters_events_and_histogram_counts(self):
        self.add_event("2026-10-30T08:29:00Z", persons=1)
        self.add_event("2026-10-30T08:30:00Z", persons=1)
        self.add_event("2026-10-30T09:15:00Z")
        self.add_event("2026-10-30T10:00:00Z", persons=1)

        window_start = local_datetime("2026-10-30T08:30:00Z")
        window_end = local_datetime("2026-10-30T10:00:00Z")
        local_date = window_start.date().isoformat()
        start_minute = window_start.hour * 60 + window_start.minute
        end_minute = window_end.hour * 60 + window_end.minute
        events = self.database.list_events(
            local_date,
            time_range=(start_minute, end_minute),
        )
        bins = self.database.event_time_counts(local_date)

        self.assertEqual(
            [event["detected_at"] for event in events],
            ["2026-10-30T09:15:00Z", "2026-10-30T08:30:00Z"],
        )
        self.assertEqual(
            self.database.count_events(
                local_date, time_range=(start_minute, end_minute)
            ),
            2,
        )
        self.assertEqual(len(bins), 48)
        self.assertEqual(bins[local_datetime("2026-10-30T08:29:00Z").hour * 2], 1)
        self.assertEqual(bins[local_datetime("2026-10-30T08:30:00Z").hour * 2], 1)
        event_time = local_datetime("2026-10-30T09:15:00Z")
        self.assertEqual(
            bins[event_time.hour * 2 + event_time.minute // 30], 1
        )
        self.assertEqual(bins[local_datetime("2026-10-30T10:00:00Z").hour * 2], 1)

    def test_rolling_window_histogram_and_activity_statistics(self):
        events = (
            ("2026-10-30T08:10:00+00:00", 1, 0, 0),
            ("2026-10-30T08:40:00+00:00", 0, 1, 0),
            ("2026-10-31T17:10:00+00:00", 0, 0, 1),
        )
        for index, (detected_at, persons, vehicles, animals) in enumerate(events):
            self.database.add_event({
                "camera_id": "front" if index < 2 else "side",
                "camera_name": "Front Door" if index < 2 else "Side Door",
                "detected_at": detected_at,
                "clip_start": detected_at,
                "clip_end": detected_at,
                "duration": 8.0 + index,
                "video_path": f"event-{index}.mp4",
                "thumbnail_path": f"event-{index}.jpg",
                "persons": persons,
                "vehicles": vehicles,
                "animals": animals,
                "classes": {},
            })

        counts = self.database.event_time_counts(
            time_bounds=("2026-10-30T00:00:00+00:00", "2026-10-31T00:00:00+00:00")
        )
        _, person_counts = self.database.event_time_activity(
            time_bounds=("2026-10-30T00:00:00+00:00", "2026-10-31T00:00:00+00:00")
        )
        statistics = self.database.surveillance_statistics()

        self.assertEqual(len(counts), 48)
        self.assertEqual(sum(counts), 2)
        self.assertEqual(counts[16], 1)
        self.assertEqual(counts[17], 1)
        self.assertEqual(person_counts[16], 1)
        self.assertEqual(person_counts[17], 0)
        self.assertEqual(statistics["videos"], 3)
        first_event_local = local_datetime(events[0][0])
        self.assertEqual(
            statistics["busiest_hours"],
            [{"hour": first_event_local.hour, "videos": 2}],
        )
        self.assertEqual(
            statistics["busiest_weekdays"],
            [{"weekday": first_event_local.strftime("%A"), "videos": 2}],
        )
        self.assertEqual(statistics["category_event_counts"], {
            "persons": 1, "vehicles": 1, "animals": 1,
        })
        self.assertEqual(len(statistics["cameras_by_video_count"]), 2)

    def test_daily_snapshots_survive_cleanup_and_report_activity_trend(self):
        today = datetime.now().astimezone().date()
        for offset in range(6, 0, -1):
            day = today - timedelta(days=offset)
            daily_count = 1 if offset >= 4 else 3
            for minute in range(daily_count):
                detected_at = (
                    datetime.combine(
                        day,
                        datetime.min.time(),
                        datetime.now().astimezone().tzinfo,
                    ).replace(hour=12, minute=minute)
                    .isoformat()
                )
                self.add_event(detected_at, vehicles=1)
            self.database.save_daily_analytics(day.isoformat())

        for _ in range(6):
            self.database.remove_oldest_event()

        report = self.database.analytics_report(days=7)
        self.assertEqual(report["total_videos"], 12)
        self.assertEqual(report["observed_days"], 6)
        self.assertEqual(report["category_event_counts"]["vehicles"], 12)
        self.assertEqual(report["detection_totals"]["vehicle_detections"], 12)
        self.assertTrue(report["trend"]["available"])
        self.assertEqual(report["trend"]["direction"], "rising")
        self.assertEqual(report["trend"]["change_percent"], 200.0)
        self.assertIn("up 200.0%", report["trend"]["commentary"])
        vehicle_trend = report["detection_trends"]["vehicle_detections"]
        self.assertTrue(vehicle_trend["available"])
        self.assertEqual(vehicle_trend["change_percent"], 200.0)

    def test_daily_snapshot_is_immutable_after_first_capture(self):
        day = (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()
        first_event = datetime.fromisoformat(f"{day}T08:00:00").astimezone().isoformat()
        second_event = datetime.fromisoformat(f"{day}T09:00:00").astimezone().isoformat()
        self.add_event(first_event)
        self.assertEqual(self.database.save_daily_analytics(day), 1)

        self.add_event(second_event)
        self.assertEqual(self.database.save_daily_analytics(day), 0)
        report = self.database.analytics_report(days=7)
        saved_day = next(item for item in report["daily"] if item["date"] == day)
        self.assertEqual(saved_day["videos"], 1)

    def test_daily_snapshot_preserves_object_detections_and_hourly_buckets(self):
        day = (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()
        detected_at = datetime.fromisoformat(f"{day}T08:15:00").astimezone().isoformat()
        self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at,
            "clip_start": detected_at,
            "clip_end": detected_at,
            "duration": 8,
            "video_path": "detection-summary.mp4",
            "thumbnail_path": "detection-summary.jpg",
            "persons": 2,
            "vehicles": 3,
            "animals": 4,
            "classes": {},
        })
        self.database.save_daily_analytics(day)
        self.database.remove_oldest_event()

        report = self.database.analytics_report(days=7)
        self.assertEqual(report["detection_totals"], {
            "person_detections": 2,
            "vehicle_detections": 3,
            "other_detections": 4,
        })
        self.assertEqual(report["hourly_detections"]["person_detections"][8], 2)
        self.assertEqual(report["hourly_detections"]["vehicle_detections"][8], 3)
        self.assertEqual(report["hourly_detections"]["other_detections"][8], 4)


if __name__ == "__main__":
    unittest.main()
