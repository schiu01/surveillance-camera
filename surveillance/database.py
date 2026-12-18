import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from surveillance.capture_policy import default_capture_settings
from surveillance.time_utils import server_timezone_name


DEFAULT_NOTIFICATION_SCHEDULE = {
    "timezone": "local",
    "hours_by_weekday": {
        str(day): list(range(24))
        for day in range(7)
    },
}

DEFAULT_CLEANUP_SETTINGS = {
    "enabled": True,
    "threshold_percent": 90.0,
    "target_percent": 70.0,
    "max_age_days": 0,
}
CLEANUP_HISTORY_LIMIT = 500


class EventDatabase:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()
        self.path.chmod(0o600)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    camera_id TEXT NOT NULL,
                    camera_name TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    clip_start TEXT NOT NULL,
                    clip_end TEXT NOT NULL,
                    duration REAL NOT NULL,
                    video_path TEXT NOT NULL UNIQUE,
                    thumbnail_path TEXT NOT NULL,
                    persons INTEGER NOT NULL DEFAULT 0,
                    vehicles INTEGER NOT NULL DEFAULT 0,
                    animals INTEGER NOT NULL DEFAULT 0,
                    classes_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            connection.execute("CREATE INDEX IF NOT EXISTS events_detected_at_idx ON events(detected_at)")
            event_columns = {row["name"] for row in connection.execute("PRAGMA table_info(events)")}
            if "overlay_state" not in event_columns:
                # pending: detection boxes are still being drawn into the clip.
                connection.execute(
                    "ALTER TABLE events ADD COLUMN overlay_state TEXT NOT NULL DEFAULT 'done'"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS events_overlay_pending_idx ON events(id) "
                "WHERE overlay_state = 'pending'"
            )
            connection.execute("CREATE INDEX IF NOT EXISTS events_camera_idx ON events(camera_id, detected_at)")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    camera_id TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    category TEXT NOT NULL,
                    direction TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS notification_deliveries_camera_time_idx
                ON notification_deliveries(camera_id, detected_at)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analytics_daily (
                    day TEXT NOT NULL,
                    camera_id TEXT NOT NULL,
                    camera_name TEXT NOT NULL,
                    videos INTEGER NOT NULL,
                    persons INTEGER NOT NULL,
                    vehicles INTEGER NOT NULL,
                    animals INTEGER NOT NULL,
                    average_duration REAL NOT NULL,
                    hourly_json TEXT NOT NULL,
                    detections_json TEXT NOT NULL DEFAULT '{}',
                    hourly_detections_json TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY (day, camera_id)
                )
                """
            )
            daily_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(analytics_daily)")
            }
            if "detections_json" not in daily_columns:
                connection.execute(
                    "ALTER TABLE analytics_daily ADD COLUMN detections_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "hourly_detections_json" not in daily_columns:
                connection.execute(
                    "ALTER TABLE analytics_daily ADD COLUMN hourly_detections_json TEXT NOT NULL DEFAULT '{}'"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analytics_snapshot_days (
                    day TEXT PRIMARY KEY,
                    generated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS analytics_event_history (
                    id INTEGER PRIMARY KEY,
                    camera_id TEXT NOT NULL,
                    camera_name TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    duration REAL NOT NULL,
                    video_path TEXT NOT NULL,
                    persons INTEGER NOT NULL DEFAULT 0,
                    vehicles INTEGER NOT NULL DEFAULT 0,
                    animals INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS camera_configs (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    username TEXT NOT NULL,
                    password TEXT NOT NULL,
                    path TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS camera_notification_preferences (
                    camera_id TEXT PRIMARY KEY,
                    notify_person INTEGER NOT NULL DEFAULT 0,
                    notify_vehicle INTEGER NOT NULL DEFAULT 0,
                    record_animal INTEGER NOT NULL DEFAULT 1,
                    notify_towards_camera INTEGER NOT NULL DEFAULT 0,
                    notify_lower_right INTEGER NOT NULL DEFAULT 0,
                    towards_camera_y REAL NOT NULL DEFAULT 0.7,
                    hot_zone_x1 REAL NOT NULL DEFAULT 0.0,
                    hot_zone_y1 REAL NOT NULL DEFAULT 0.7,
                    hot_zone_x2 REAL NOT NULL DEFAULT 1.0,
                    hot_zone_y2 REAL NOT NULL DEFAULT 1.0,
                    FOREIGN KEY(camera_id) REFERENCES camera_configs(id) ON DELETE CASCADE
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS cleanup_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    events_removed INTEGER NOT NULL DEFAULT 0,
                    files_removed INTEGER NOT NULL DEFAULT 0,
                    bytes_freed INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL,
                    used_bytes_before INTEGER NOT NULL,
                    used_bytes_after INTEGER NOT NULL,
                    used_percent_before REAL NOT NULL,
                    used_percent_after REAL NOT NULL,
                    threshold_percent REAL NOT NULL,
                    target_percent REAL NOT NULL,
                    max_age_days INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL NOT NULL DEFAULT 0,
                    snapshots_removed INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cleanup_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(cleanup_runs)")
            }
            if "snapshots_removed" not in cleanup_columns:
                connection.execute(
                    "ALTER TABLE cleanup_runs ADD COLUMN snapshots_removed INTEGER NOT NULL DEFAULT 0"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS cleanup_runs_started_idx ON cleanup_runs(started_at)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS camera_capture_settings (
                    camera_id TEXT PRIMARY KEY,
                    settings_json TEXT NOT NULL,
                    FOREIGN KEY(camera_id) REFERENCES camera_configs(id) ON DELETE CASCADE
                )
                """
            )
            preference_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(camera_notification_preferences)"
                )
            }
            if "record_animal" not in preference_columns:
                connection.execute(
                    "ALTER TABLE camera_notification_preferences "
                    "ADD COLUMN record_animal INTEGER NOT NULL DEFAULT 1"
                )
            for column, default in (
                ("hot_zone_x1", "0.0"),
                ("hot_zone_y1", "0.7"),
                ("hot_zone_x2", "1.0"),
                ("hot_zone_y2", "1.0"),
            ):
                if column not in preference_columns:
                    connection.execute(
                        f"ALTER TABLE camera_notification_preferences "
                        f"ADD COLUMN {column} REAL NOT NULL DEFAULT {default}"
                    )
                    if column == "hot_zone_y1" and "towards_camera_y" in preference_columns:
                        connection.execute(
                            "UPDATE camera_notification_preferences "
                            "SET hot_zone_y1 = towards_camera_y"
                        )
            connection.execute(
                """
                INSERT OR IGNORE INTO app_settings(key, value)
                VALUES (
                    'email_notifications',
                    '{"enabled":false,"smtp_host":"","smtp_port":587,"security":"starttls","username":"","password":"","from_email":"","to_email":"","cooldown_minutes":60}'
                )
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO app_settings(key, value)
                VALUES ('whatsapp_notifications', '{"enabled":false,"phone_number":"","cooldown_minutes":60}')
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO app_settings(key, value)
                VALUES ('notification_schedule', ?)
                """,
                (json.dumps(DEFAULT_NOTIFICATION_SCHEDULE),),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO camera_notification_preferences(camera_id)
                SELECT id FROM camera_configs
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO analytics_event_history (
                    id, camera_id, camera_name, detected_at, duration, video_path,
                    persons, vehicles, animals
                )
                SELECT id, camera_id, camera_name, detected_at, duration, video_path,
                       persons, vehicles, animals
                FROM events
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS analytics_event_history_detected_idx
                ON analytics_event_history(detected_at, id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS analytics_event_history_date_idx
                ON analytics_event_history(date(detected_at), camera_id)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS analytics_event_history_datetime_idx
                ON analytics_event_history(datetime(detected_at), camera_id)
                """
            )
        self._rebuild_local_analytics_snapshots()

    def _rebuild_local_analytics_snapshots(self) -> None:
        timezone_name = server_timezone_name()
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'analytics_timezone'"
            ).fetchone()
            previous_timezone = json.loads(row["value"]) if row else None
            if previous_timezone == timezone_name:
                return

            old_snapshot_days = [
                row["day"]
                for row in connection.execute(
                    "SELECT day FROM analytics_snapshot_days"
                ).fetchall()
            ]
            if old_snapshot_days:
                today = datetime.now().astimezone().date().isoformat()
                days = {
                    row["day"]
                    for row in connection.execute(
                        """
                        SELECT DISTINCT date(detected_at, 'localtime') AS day
                        FROM analytics_event_history
                        WHERE date(detected_at, 'localtime') < ?
                        """,
                        (today,),
                    ).fetchall()
                }
                for old_day in old_snapshot_days:
                    utc_midday = datetime.fromisoformat(old_day).replace(
                        hour=12, tzinfo=timezone.utc
                    )
                    mapped_day = utc_midday.astimezone().date().isoformat()
                    if mapped_day < today:
                        days.add(mapped_day)

                connection.execute("DELETE FROM analytics_daily")
                connection.execute("DELETE FROM analytics_snapshot_days")
                for day in sorted(days):
                    self._save_local_daily_snapshot(connection, day)

            connection.execute(
                """
                INSERT INTO app_settings(key, value)
                VALUES ('analytics_timezone', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(timezone_name),),
            )

    @staticmethod
    def _save_local_daily_snapshot(
        connection: sqlite3.Connection, day: str
    ) -> int:
        camera_rows = connection.execute(
            """
            SELECT camera_id, camera_name, COUNT(*) AS videos,
                   SUM(persons > 0) AS persons,
                   SUM(vehicles > 0) AS vehicles,
                   SUM(animals > 0) AS animals,
                   SUM(persons) AS person_detections,
                   SUM(vehicles) AS vehicle_detections,
                   SUM(animals) AS other_detections,
                   AVG(duration) AS average_duration
            FROM analytics_event_history
            WHERE date(detected_at, 'localtime') = ?
            GROUP BY camera_id, camera_name
            """,
            (day,),
        ).fetchall()
        hourly_rows = connection.execute(
            """
            SELECT camera_id,
                   CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) AS hour,
                   COUNT(*) AS videos,
                   SUM(persons) AS person_detections,
                   SUM(vehicles) AS vehicle_detections,
                   SUM(animals) AS other_detections
            FROM analytics_event_history
            WHERE date(detected_at, 'localtime') = ?
            GROUP BY camera_id, hour
            """,
            (day,),
        ).fetchall()
        hourly_by_camera: dict[str, list[int]] = {}
        detections_by_camera: dict[str, dict[str, list[int]]] = {}
        for row in hourly_rows:
            if row["hour"] is None:
                continue
            hourly_by_camera.setdefault(row["camera_id"], [0] * 24)[row["hour"]] = int(
                row["videos"]
            )
            metrics = detections_by_camera.setdefault(
                row["camera_id"],
                {
                    "person_detections": [0] * 24,
                    "vehicle_detections": [0] * 24,
                    "other_detections": [0] * 24,
                },
            )
            for metric in metrics:
                metrics[metric][row["hour"]] = int(row[metric])

        connection.execute(
            """
            INSERT INTO analytics_snapshot_days (day, generated_at)
            VALUES (?, ?)
            """,
            (day, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        for row in camera_rows:
            detection_totals = {
                "person_detections": int(row["person_detections"]),
                "vehicle_detections": int(row["vehicle_detections"]),
                "other_detections": int(row["other_detections"]),
            }
            connection.execute(
                """
                INSERT INTO analytics_daily (
                    day, camera_id, camera_name, videos, persons, vehicles,
                    animals, average_duration, hourly_json, detections_json,
                    hourly_detections_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    day,
                    row["camera_id"],
                    row["camera_name"],
                    row["videos"],
                    row["persons"],
                    row["vehicles"],
                    row["animals"],
                    row["average_duration"],
                    json.dumps(hourly_by_camera.get(row["camera_id"], [0] * 24)),
                    json.dumps(detection_totals),
                    json.dumps(detections_by_camera.get(
                        row["camera_id"],
                        {
                            "person_detections": [0] * 24,
                            "vehicle_detections": [0] * 24,
                            "other_detections": [0] * 24,
                        },
                    )),
                ),
            )
        return len(camera_rows)

    def initialize_configuration(
        self, settings: dict[str, Any], cameras: list[dict[str, Any]]
    ) -> None:
        with self.connect() as connection:
            configured = connection.execute(
                "SELECT 1 FROM app_settings WHERE key = 'model_path'"
            ).fetchone()
            if not configured:
                connection.executemany(
                    "INSERT OR IGNORE INTO app_settings(key, value) VALUES (?, ?)",
                    [(key, json.dumps(value)) for key, value in settings.items()],
                )
                connection.executemany(
                    """
                    INSERT INTO camera_configs (
                        id, name, host, port, username, password, path
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            camera["id"], camera["name"], camera["host"], camera["port"],
                            camera["username"], camera["password"], camera["path"],
                        )
                        for camera in cameras
                    ],
                )
            connection.execute(
                """
                INSERT OR IGNORE INTO camera_notification_preferences(camera_id)
                SELECT id FROM camera_configs
                """
            )

    def load_configuration(self) -> dict[str, Any]:
        with self.connect() as connection:
            settings = {
                row["key"]: json.loads(row["value"])
                for row in connection.execute("SELECT key, value FROM app_settings")
            }
            cameras = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT id, name, host, port, username, password, path
                    FROM camera_configs
                    ORDER BY name COLLATE NOCASE, id
                    """
                )
            ]
            notification_preferences = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT camera_id, notify_person, notify_vehicle, record_animal,
                           notify_towards_camera, notify_lower_right, towards_camera_y,
                           hot_zone_x1, hot_zone_y1, hot_zone_x2, hot_zone_y2
                    FROM camera_notification_preferences
                    ORDER BY camera_id
                    """
                )
            ]
            capture_settings = {
                row["camera_id"]: json.loads(row["settings_json"])
                for row in connection.execute(
                    "SELECT camera_id, settings_json FROM camera_capture_settings"
                )
            }
        if not settings:
            return {}
        stitch_layouts = settings.pop("stitch_layouts", [])
        settings.pop("disk_cleanup", None)
        settings.pop("timeline_snapshots", None)
        email_notifications = settings.pop("email_notifications", {})
        whatsapp_notifications = settings.pop("whatsapp_notifications", {})
        notification_schedule = settings.pop(
            "notification_schedule", DEFAULT_NOTIFICATION_SCHEDULE
        )
        settings.pop("analytics_timezone", None)
        return {
            "settings": settings,
            "cameras": cameras,
            "email_notifications": email_notifications,
            "whatsapp_notifications": whatsapp_notifications,
            "notification_schedule": notification_schedule,
            "camera_notification_preferences": notification_preferences,
            "camera_capture_settings": {
                camera["id"]: capture_settings.get(camera["id"], default_capture_settings())
                for camera in cameras
            },
            "stitch_layouts": stitch_layouts,
        }

    def load_stitch_layouts(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'stitch_layouts'"
            ).fetchone()
        return json.loads(row["value"]) if row else []

    def save_stitch_layouts(self, layouts: list[dict[str, Any]]) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO app_settings(key, value) VALUES ('stitch_layouts', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(layouts),),
            )

    def save_configuration(
        self,
        settings: dict[str, Any],
        cameras: list[dict[str, Any]],
        email_notifications: dict[str, Any] | None = None,
        camera_notification_preferences: list[dict[str, Any]] | None = None,
        whatsapp_notifications: dict[str, Any] | None = None,
        notification_schedule: dict[str, Any] | None = None,
        camera_capture_settings: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        with self.connect() as connection:
            existing_capture_settings = {
                row["camera_id"]: row["settings_json"]
                for row in connection.execute(
                    "SELECT camera_id, settings_json FROM camera_capture_settings"
                )
            }
            existing_passwords = {
                row["id"]: row["password"]
                for row in connection.execute("SELECT id, password FROM camera_configs")
            }
            existing_email = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'email_notifications'"
            ).fetchone()
            existing_email_config = (
                json.loads(existing_email["value"]) if existing_email else {}
            )
            existing_whatsapp = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'whatsapp_notifications'"
            ).fetchone()
            existing_whatsapp_config = (
                json.loads(existing_whatsapp["value"]) if existing_whatsapp else {}
            )
            existing_preferences = {
                row["camera_id"]: dict(row)
                for row in connection.execute(
                    "SELECT * FROM camera_notification_preferences"
                )
            }
            connection.execute("DELETE FROM camera_configs")
            connection.executemany(
                """
                INSERT INTO camera_configs (
                    id, name, host, port, username, password, path
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        camera["id"],
                        camera["name"],
                        camera["host"],
                        camera["port"],
                        camera["username"],
                        camera["password"] or existing_passwords.get(camera["id"], ""),
                        camera["path"],
                    )
                    for camera in cameras
                ],
            )
            preference_by_id = existing_preferences | {
                preference["camera_id"]: preference
                for preference in (camera_notification_preferences or [])
            }
            connection.execute("DELETE FROM camera_notification_preferences")
            connection.executemany(
                """
                INSERT INTO camera_notification_preferences (
                    camera_id, notify_person, notify_vehicle, record_animal,
                    notify_towards_camera, notify_lower_right, towards_camera_y,
                    hot_zone_x1, hot_zone_y1, hot_zone_x2, hot_zone_y2
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        camera["id"],
                        int(bool(preference_by_id.get(camera["id"], {}).get("notify_person"))),
                        int(bool(preference_by_id.get(camera["id"], {}).get("notify_vehicle"))),
                        int(bool(preference_by_id.get(camera["id"], {}).get("record_animal", True))),
                        int(bool(preference_by_id.get(camera["id"], {}).get("notify_towards_camera"))),
                        int(bool(preference_by_id.get(camera["id"], {}).get("notify_lower_right"))),
                        float(preference_by_id.get(camera["id"], {}).get(
                            "towards_camera_y",
                            preference_by_id.get(camera["id"], {}).get("hot_zone_y1", 0.7),
                        )),
                        float(preference_by_id.get(camera["id"], {}).get("hot_zone_x1", 0.0)),
                        float(preference_by_id.get(camera["id"], {}).get(
                            "hot_zone_y1",
                            preference_by_id.get(camera["id"], {}).get("towards_camera_y", 0.7),
                        )),
                        float(preference_by_id.get(camera["id"], {}).get("hot_zone_x2", 1.0)),
                        float(preference_by_id.get(camera["id"], {}).get("hot_zone_y2", 1.0)),
                    )
                    for camera in cameras
                ],
            )
            connection.execute("DELETE FROM camera_capture_settings")
            connection.executemany(
                """
                INSERT INTO camera_capture_settings(camera_id, settings_json)
                VALUES (?, ?)
                """,
                [
                    (
                        camera["id"],
                        json.dumps(camera_capture_settings[camera["id"]])
                        if camera_capture_settings and camera["id"] in camera_capture_settings
                        else existing_capture_settings.get(
                            camera["id"], json.dumps(default_capture_settings())
                        ),
                    )
                    for camera in cameras
                ],
            )
            email_config = dict(email_notifications or existing_email_config)
            if not email_config.get("password") and existing_email_config.get("password"):
                email_config["password"] = existing_email_config["password"]
            whatsapp_config = dict(
                whatsapp_notifications or existing_whatsapp_config
            )
            existing_schedule = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'notification_schedule'"
            ).fetchone()
            existing_schedule_config = (
                json.loads(existing_schedule["value"]) if existing_schedule else
                DEFAULT_NOTIFICATION_SCHEDULE
            )
            schedule_config = (
                notification_schedule
                if notification_schedule is not None
                else existing_schedule_config
            )
            connection.executemany(
                """
                INSERT INTO app_settings(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                [
                    (key, json.dumps(value))
                    for key, value in (
                        *settings.items(),
                        ("email_notifications", email_config),
                        ("whatsapp_notifications", whatsapp_config),
                        ("notification_schedule", schedule_config),
                    )
                ],
            )

    def add_event(self, event: dict[str, Any]) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO events (
                    camera_id, camera_name, detected_at, clip_start, clip_end, duration,
                    video_path, thumbnail_path, persons, vehicles, animals, classes_json,
                    overlay_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event["camera_id"], event["camera_name"], event["detected_at"],
                    event["clip_start"], event["clip_end"], event["duration"],
                    event["video_path"], event["thumbnail_path"], event["persons"],
                    event["vehicles"], event["animals"], json.dumps(event["classes"]),
                    event.get("overlay_state", "done"),
                ),
            )
            event_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO analytics_event_history (
                    id, camera_id, camera_name, detected_at, duration, video_path,
                    persons, vehicles, animals
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event["camera_id"],
                    event["camera_name"],
                    event["detected_at"],
                    event["duration"],
                    event["video_path"],
                    event["persons"],
                    event["vehicles"],
                    event["animals"],
                ),
            )
            return event_id

    def add_notification_delivery(
        self,
        camera_id: str,
        detected_at: str,
        channel: str,
        category: str,
        direction: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO notification_deliveries (
                    camera_id, detected_at, channel, category, direction
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (camera_id, detected_at, channel, category, direction),
            )

    def list_dates(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT date(detected_at, 'localtime') AS date,
                       COUNT(*) AS videos,
                       SUM(persons > 0) AS persons,
                       SUM(vehicles > 0) AS vehicles,
                       SUM(animals > 0) AS other
                FROM events
                GROUP BY date(detected_at, 'localtime')
                ORDER BY date DESC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def list_events(
        self,
        date: str | None,
        limit: int = 24,
        before: tuple[str, int] | None = None,
        categories: tuple[str, ...] = (),
        time_range: tuple[int, int] | None = None,
        time_bounds: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        category_columns = {
            "persons": "persons",
            "vehicles": "vehicles",
            "animals": "animals",
        }
        conditions = []
        parameters: tuple[Any, ...] = ()
        if time_bounds is not None:
            conditions.append(
                "datetime(detected_at) >= datetime(?) AND datetime(detected_at) < datetime(?)"
            )
            parameters = (*parameters, *time_bounds)
        elif date is not None:
            conditions.append("date(detected_at, 'localtime') = ?")
            parameters = (*parameters, date)
        else:
            raise ValueError("An event date or time window is required.")
        if categories:
            conditions.append("(" + " OR ".join(
                f"{category_columns[category]} > 0" for category in categories
            ) + ")")
        if time_range is not None:
            if date is None:
                raise ValueError("A date is required for a minute-of-day time range.")
            start, end = self._time_bounds(date, time_range)
            conditions.append(
                "datetime(detected_at, 'localtime') >= datetime(?) "
                "AND datetime(detected_at, 'localtime') < datetime(?)"
            )
            parameters = (*parameters, start, end)
        if before is not None:
            conditions.append("(detected_at < ? OR (detected_at = ? AND id < ?))")
            parameters = (*parameters, before[0], before[0], before[1])
        where = " AND ".join(conditions)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, camera_id, camera_name, detected_at, duration,
                       thumbnail_path, persons, vehicles, animals, classes_json, overlay_state,
                       (
                           SELECT GROUP_CONCAT(DISTINCT delivery.channel)
                           FROM notification_deliveries AS delivery
                           WHERE delivery.camera_id = events.camera_id
                             AND julianday(delivery.detected_at)
                                 BETWEEN julianday(events.clip_start)
                                     AND julianday(events.clip_end)
                       ) AS alert_channels
                FROM events
                WHERE {where}
                ORDER BY detected_at DESC, id DESC
                LIMIT ?
                """,
                (*parameters, limit),
            ).fetchall()
            result = []
            for row in rows:
                event = dict(row)
                event["classes"] = json.loads(event.pop("classes_json"))
                event["alert_channels"] = sorted(
                    filter(None, (event.pop("alert_channels") or "").split(","))
                )
                result.append(event)
            return result

    def count_events(
        self,
        date: str | None,
        categories: tuple[str, ...] = (),
        time_range: tuple[int, int] | None = None,
        time_bounds: tuple[str, str] | None = None,
    ) -> int:
        category_columns = {
            "persons": "persons",
            "vehicles": "vehicles",
            "animals": "animals",
        }
        conditions = []
        parameters: tuple[Any, ...] = ()
        if time_bounds is not None:
            conditions.append(
                "datetime(detected_at) >= datetime(?) AND datetime(detected_at) < datetime(?)"
            )
            parameters = (*parameters, *time_bounds)
        elif date is not None:
            conditions.append("date(detected_at, 'localtime') = ?")
            parameters = (*parameters, date)
        else:
            raise ValueError("An event date or time window is required.")
        if categories:
            conditions.append("(" + " OR ".join(
                f"{category_columns[category]} > 0" for category in categories
            ) + ")")
        if time_range is not None:
            if date is None:
                raise ValueError("A date is required for a minute-of-day time range.")
            start, end = self._time_bounds(date, time_range)
            conditions.append(
                "datetime(detected_at, 'localtime') >= datetime(?) "
                "AND datetime(detected_at, 'localtime') < datetime(?)"
            )
            parameters = (*parameters, start, end)
        where = " AND ".join(conditions)
        with self.connect() as connection:
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS count
                FROM events
                WHERE {where}
                """,
                parameters,
            ).fetchone()
            return int(row["count"])

    def event_time_activity(
        self,
        date: str | None = None,
        categories: tuple[str, ...] = (),
        time_bounds: tuple[str, str] | None = None,
    ) -> tuple[list[int], list[int]]:
        category_columns = {
            "persons": "persons",
            "vehicles": "vehicles",
            "animals": "animals",
        }
        conditions = []
        parameters: tuple[Any, ...] = ()
        if time_bounds is not None:
            start_epoch = int(datetime.fromisoformat(time_bounds[0]).timestamp())
            end_epoch = int(datetime.fromisoformat(time_bounds[1]).timestamp())
            conditions.append(
                "datetime(detected_at) >= datetime(?) AND datetime(detected_at) < datetime(?)"
            )
            parameters = (*parameters, *time_bounds)
            bucket_expression = (
                f"CAST((strftime('%s', detected_at) - {start_epoch}) / 1800 AS INTEGER)"
            )
            bin_count = (end_epoch - start_epoch + 1799) // 1800
        elif date is not None:
            conditions.append("date(detected_at, 'localtime') = ?")
            parameters = (*parameters, date)
            bucket_expression = (
                "(CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) * 60 "
                "+ CAST(strftime('%M', datetime(detected_at, 'localtime')) AS INTEGER)) / 30"
            )
            bin_count = 48
        else:
            raise ValueError("A date or time window is required.")
        if categories:
            conditions.append("(" + " OR ".join(
                f"{category_columns[category]} > 0" for category in categories
            ) + ")")
        where = " AND ".join(conditions)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    {bucket_expression} AS bucket,
                    COUNT(*) AS count,
                    SUM(persons > 0) AS person_videos
                FROM events
                WHERE {where}
                GROUP BY bucket
                """,
                parameters,
            ).fetchall()
        counts = [0] * bin_count
        person_counts = [0] * bin_count
        for row in rows:
            if row["bucket"] is not None and 0 <= row["bucket"] < len(counts):
                counts[row["bucket"]] = int(row["count"])
                person_counts[row["bucket"]] = int(row["person_videos"])
        return counts, person_counts

    def event_time_counts(
        self,
        date: str | None = None,
        categories: tuple[str, ...] = (),
        time_bounds: tuple[str, str] | None = None,
    ) -> list[int]:
        counts, _ = self.event_time_activity(date, categories, time_bounds)
        return counts

    def surveillance_statistics(self) -> dict[str, Any]:
        weekday_names = (
            "Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"
        )
        with self.connect() as connection:
            totals = connection.execute(
                """
                SELECT COUNT(*) AS videos,
                       COALESCE(AVG(duration), 0) AS average_duration,
                       COALESCE(SUM(persons > 0), 0) AS person_events,
                       COALESCE(SUM(vehicles > 0), 0) AS vehicle_events,
                       COALESCE(SUM(animals > 0), 0) AS animal_events,
                       COUNT(DISTINCT date(detected_at, 'localtime')) AS active_days
                FROM events
                """
            ).fetchone()
            hourly_rows = connection.execute(
                """
                SELECT CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) AS hour,
                       COUNT(*) AS videos
                FROM events
                GROUP BY hour
                ORDER BY hour
                """
            ).fetchall()
            weekday_rows = connection.execute(
                """
                SELECT CAST(strftime('%w', datetime(detected_at, 'localtime')) AS INTEGER) AS weekday,
                       COUNT(*) AS videos
                FROM events
                GROUP BY weekday
                ORDER BY weekday
                """
            ).fetchall()
            camera_rows = connection.execute(
                """
                SELECT camera_id, camera_name, COUNT(*) AS videos
                FROM events
                GROUP BY camera_id, camera_name
                ORDER BY videos DESC, camera_id
                """
            ).fetchall()

        hourly = [0] * 24
        for row in hourly_rows:
            if row["hour"] is not None:
                hourly[row["hour"]] = int(row["videos"])
        weekdays = [0] * 7
        for row in weekday_rows:
            if row["weekday"] is not None:
                weekdays[row["weekday"]] = int(row["videos"])
        peak_hours = [
            {"hour": hour, "videos": count}
            for hour, count in enumerate(hourly)
            if count and count == max(hourly, default=0)
        ]
        peak_weekdays = [
            {"weekday": weekday_names[index], "videos": count}
            for index, count in enumerate(weekdays)
            if count and count == max(weekdays, default=0)
        ]
        return {
            "timezone": server_timezone_name(),
            "videos": int(totals["videos"]),
            "active_days": int(totals["active_days"]),
            "average_duration_seconds": round(float(totals["average_duration"]), 2),
            "category_event_counts": {
                "persons": int(totals["person_events"]),
                "vehicles": int(totals["vehicle_events"]),
                "animals": int(totals["animal_events"]),
            },
            "hourly": hourly,
            "weekday": [
                {"weekday": weekday_names[index], "videos": count}
                for index, count in enumerate(weekdays)
            ],
            "busiest_hours": peak_hours,
            "busiest_weekdays": peak_weekdays,
            "cameras_by_video_count": [dict(row) for row in camera_rows],
        }

    def save_daily_analytics(self, day: str) -> int:
        """Persist a server-local day snapshot so trends survive media cleanup."""
        hourly_by_camera: dict[str, list[int]] = {}
        hourly_detections_by_camera: dict[str, dict[str, list[int]]] = {}
        camera_rows: list[sqlite3.Row]
        with self.connect() as connection:
            camera_rows = connection.execute(
                """
                SELECT camera_id, camera_name, COUNT(*) AS videos,
                       SUM(persons > 0) AS persons,
                       SUM(vehicles > 0) AS vehicles,
                       SUM(animals > 0) AS animals,
                       SUM(persons) AS person_detections,
                       SUM(vehicles) AS vehicle_detections,
                       SUM(animals) AS other_detections,
                       AVG(duration) AS average_duration
                FROM analytics_event_history
                WHERE date(detected_at, 'localtime') = ?
                GROUP BY camera_id, camera_name
                """,
                (day,),
            ).fetchall()
            hourly_rows = connection.execute(
                """
                SELECT camera_id,
                       CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) AS hour,
                       COUNT(*) AS videos,
                       SUM(persons) AS person_detections,
                       SUM(vehicles) AS vehicle_detections,
                       SUM(animals) AS other_detections
                FROM analytics_event_history
                WHERE date(detected_at, 'localtime') = ?
                GROUP BY camera_id, hour
                """,
                (day,),
            ).fetchall()
            for row in hourly_rows:
                counts = hourly_by_camera.setdefault(row["camera_id"], [0] * 24)
                if row["hour"] is not None:
                    counts[row["hour"]] = int(row["videos"])
                    camera_detections = hourly_detections_by_camera.setdefault(
                        row["camera_id"],
                        {
                            "person_detections": [0] * 24,
                            "vehicle_detections": [0] * 24,
                            "other_detections": [0] * 24,
                        },
                    )
                    for metric in camera_detections:
                        camera_detections[metric][row["hour"]] = int(row[metric])

            generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            snapshot_marker = connection.execute(
                """
                INSERT INTO analytics_snapshot_days (day, generated_at)
                VALUES (?, ?)
                ON CONFLICT(day) DO NOTHING
                """,
                (day, generated_at),
            )
            if snapshot_marker.rowcount == 0:
                for row in camera_rows:
                    detection_totals = {
                        "person_detections": int(row["person_detections"]),
                        "vehicle_detections": int(row["vehicle_detections"]),
                        "other_detections": int(row["other_detections"]),
                    }
                    connection.execute(
                        """
                        UPDATE analytics_daily
                        SET detections_json = CASE
                                WHEN detections_json = '{}' THEN ?
                                ELSE detections_json
                            END,
                            hourly_detections_json = CASE
                                WHEN hourly_detections_json = '{}' THEN ?
                                ELSE hourly_detections_json
                            END
                        WHERE day = ? AND camera_id = ?
                        """,
                        (
                            json.dumps(detection_totals),
                            json.dumps(hourly_detections_by_camera.get(
                                row["camera_id"],
                                {
                                    "person_detections": [0] * 24,
                                    "vehicle_detections": [0] * 24,
                                    "other_detections": [0] * 24,
                                },
                            )),
                            day,
                            row["camera_id"],
                        ),
                    )
                return 0
            for row in camera_rows:
                detection_totals = {
                    "person_detections": int(row["person_detections"]),
                    "vehicle_detections": int(row["vehicle_detections"]),
                    "other_detections": int(row["other_detections"]),
                }
                connection.execute(
                    """
                    INSERT INTO analytics_daily (
                        day, camera_id, camera_name, videos, persons, vehicles,
                        animals, average_duration, hourly_json, detections_json,
                        hourly_detections_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(day, camera_id) DO NOTHING
                    """,
                    (
                        day,
                        row["camera_id"],
                        row["camera_name"],
                        row["videos"],
                        row["persons"],
                        row["vehicles"],
                        row["animals"],
                        row["average_duration"],
                        json.dumps(hourly_by_camera.get(row["camera_id"], [0] * 24)),
                        json.dumps(detection_totals),
                        json.dumps(hourly_detections_by_camera.get(
                            row["camera_id"],
                            {
                                "person_detections": [0] * 24,
                                "vehicle_detections": [0] * 24,
                                "other_detections": [0] * 24,
                            },
                        )),
                    ),
                )
        return len(camera_rows)

    def analytics_report(self, days: int = 30, camera_id: str | None = None) -> dict[str, Any]:
        if not 1 <= days <= 365:
            raise ValueError("days must be between 1 and 365")
        today = datetime.now().astimezone().date()
        start_day = today - timedelta(days=days - 1)
        start_date = start_day.isoformat()
        end_date = today.isoformat()

        with self.connect() as connection:
            camera_rows = connection.execute(
                """
                SELECT camera_id, camera_name FROM events
                GROUP BY camera_id, camera_name
                UNION
                SELECT camera_id, camera_name FROM analytics_daily
                GROUP BY camera_id, camera_name
                ORDER BY camera_name, camera_id
                """
            ).fetchall()
            cameras = [dict(row) for row in camera_rows]
            camera_ids = {camera["camera_id"] for camera in cameras}
            if camera_id is not None and camera_id not in camera_ids:
                raise ValueError("Unknown camera_id")

            snapshot_query = """
                SELECT day, camera_id, camera_name, videos, persons, vehicles,
                       animals, average_duration, hourly_json, detections_json,
                       hourly_detections_json
                FROM analytics_daily
                WHERE day BETWEEN ? AND ?
            """
            snapshot_parameters: tuple[Any, ...] = (start_date, end_date)
            if camera_id is not None:
                snapshot_query += " AND camera_id = ?"
                snapshot_parameters += (camera_id,)
            snapshots = connection.execute(
                snapshot_query, snapshot_parameters
            ).fetchall()
            snapshot_days = {
                row["day"]
                for row in connection.execute(
                    """
                    SELECT day FROM analytics_snapshot_days
                    WHERE day BETWEEN ? AND ?
                    """,
                    (start_date, end_date),
                ).fetchall()
            }

            live_query = """
                SELECT date(detected_at, 'localtime') AS day, COUNT(*) AS videos,
                       SUM(persons > 0) AS persons,
                       SUM(vehicles > 0) AS vehicles,
                       SUM(animals > 0) AS animals,
                       SUM(persons) AS person_detections,
                       SUM(vehicles) AS vehicle_detections,
                       SUM(animals) AS other_detections,
                       AVG(duration) AS average_duration
                FROM events
                WHERE date(detected_at, 'localtime') BETWEEN ? AND ?
            """
            live_parameters: tuple[Any, ...] = (start_date, end_date)
            if camera_id is not None:
                live_query += " AND camera_id = ?"
                live_parameters += (camera_id,)
            live_query += " GROUP BY date(detected_at, 'localtime')"
            live_rows = connection.execute(live_query, live_parameters).fetchall()

            hourly_query = """
                SELECT date(detected_at, 'localtime') AS day,
                       CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) AS hour,
                       COUNT(*) AS videos,
                       SUM(persons) AS person_detections,
                       SUM(vehicles) AS vehicle_detections,
                       SUM(animals) AS other_detections
                FROM events
                WHERE date(detected_at, 'localtime') BETWEEN ? AND ?
            """
            hourly_parameters: tuple[Any, ...] = (start_date, end_date)
            if camera_id is not None:
                hourly_query += " AND camera_id = ?"
                hourly_parameters += (camera_id,)
            hourly_query += " GROUP BY date(detected_at, 'localtime'), hour"
            live_hourly_rows = connection.execute(
                hourly_query, hourly_parameters
            ).fetchall()

        daily_map: dict[str, dict[str, Any]] = {}

        def new_day(day: str) -> dict[str, Any]:
            return {
                "date": day,
                "videos": 0,
                "persons": 0,
                "vehicles": 0,
                "animals": 0,
                "person_detections": 0,
                "vehicle_detections": 0,
                "other_detections": 0,
                "average_duration_seconds": 0.0,
                "hourly": [0] * 24,
                "hourly_detections": {
                    "person_detections": [0] * 24,
                    "vehicle_detections": [0] * 24,
                    "other_detections": [0] * 24,
                },
                "data_available": False,
            }

        for row in snapshots:
            item = daily_map.setdefault(row["day"], new_day(row["day"]))
            item["data_available"] = True
            item["videos"] += int(row["videos"])
            item["persons"] += int(row["persons"])
            item["vehicles"] += int(row["vehicles"])
            item["animals"] += int(row["animals"])
            detections = json.loads(row["detections_json"] or "{}")
            for metric in ("person_detections", "vehicle_detections", "other_detections"):
                item[metric] += int(detections.get(metric, 0))
            item["average_duration_seconds"] += (
                float(row["average_duration"]) * int(row["videos"])
            )
            for hour, count in enumerate(json.loads(row["hourly_json"])):
                item["hourly"][hour] += int(count)
            hourly_detections = json.loads(row["hourly_detections_json"] or "{}")
            for metric in item["hourly_detections"]:
                for hour, count in enumerate(hourly_detections.get(metric, [0] * 24)):
                    item["hourly_detections"][metric][hour] += int(count)
        for item in daily_map.values():
            if item["videos"]:
                item["average_duration_seconds"] /= item["videos"]
        for day in snapshot_days:
            daily_map.setdefault(day, new_day(day))["data_available"] = True

        live_by_day = {row["day"]: row for row in live_rows}
        live_hourly: dict[str, list[int]] = {}
        live_hourly_detections: dict[str, dict[str, list[int]]] = {}
        for row in live_hourly_rows:
            if row["hour"] is not None:
                counts = live_hourly.setdefault(row["day"], [0] * 24)
                counts[row["hour"]] = int(row["videos"])
                detection_counts = live_hourly_detections.setdefault(
                    row["day"],
                    {
                        "person_detections": [0] * 24,
                        "vehicle_detections": [0] * 24,
                        "other_detections": [0] * 24,
                    },
                )
                for metric in detection_counts:
                    detection_counts[metric][row["hour"]] = int(row[metric])

        for day, row in live_by_day.items():
            if day in snapshot_days and day != end_date:
                continue
            item = new_day(day)
            item.update({
                "videos": int(row["videos"]),
                "persons": int(row["persons"]),
                "vehicles": int(row["vehicles"]),
                "animals": int(row["animals"]),
                "person_detections": int(row["person_detections"]),
                "vehicle_detections": int(row["vehicle_detections"]),
                "other_detections": int(row["other_detections"]),
                "average_duration_seconds": float(row["average_duration"]),
                "hourly": live_hourly.get(day, [0] * 24),
                "hourly_detections": live_hourly_detections.get(
                    day,
                    {
                        "person_detections": [0] * 24,
                        "vehicle_detections": [0] * 24,
                        "other_detections": [0] * 24,
                    },
                ),
                "data_available": True,
            })
            daily_map[day] = item

        daily = [
            daily_map.get((start_day + timedelta(days=index)).isoformat())
            or new_day((start_day + timedelta(days=index)).isoformat())
            for index in range(days)
        ]
        hourly = [sum(item["hourly"][hour] for item in daily) for hour in range(24)]
        hourly_detections = {
            metric: [
                sum(item["hourly_detections"][metric][hour] for item in daily)
                for hour in range(24)
            ]
            for metric in ("person_detections", "vehicle_detections", "other_detections")
        }
        weekday_counts = [0] * 7
        weekday_observed_days = [0] * 7
        weekday_detections = {
            metric: [0] * 7
            for metric in ("person_detections", "vehicle_detections", "other_detections")
        }
        for item in daily:
            weekday = datetime.strptime(item["date"], "%Y-%m-%d").weekday()
            weekday_counts[weekday] += item["videos"]
            weekday_observed_days[weekday] += int(item["data_available"])
            for metric in weekday_detections:
                weekday_detections[metric][weekday] += item[metric]
        total_videos = sum(item["videos"] for item in daily)
        observed_days = sum(item["data_available"] for item in daily)
        category_totals = {
            key: sum(item[key] for item in daily)
            for key in ("persons", "vehicles", "animals")
        }
        detection_totals = {
            metric: sum(item[metric] for item in daily)
            for metric in ("person_detections", "vehicle_detections", "other_detections")
        }
        duration_events = sum(item["videos"] for item in daily)
        average_duration = (
            sum(item["average_duration_seconds"] * item["videos"] for item in daily)
            / duration_events
            if duration_events else 0.0
        )

        completed_days = daily[:-1] if days > 1 else []
        midpoint = len(completed_days) // 2
        previous = completed_days[:midpoint]
        recent = completed_days[midpoint:]
        previous_days = {item["date"] for item in previous}
        recent_days = {item["date"] for item in recent}
        comparison_ready = (
            previous
            and recent
            and previous_days.issubset(snapshot_days)
            and recent_days.issubset(snapshot_days)
        )

        def summarize_trend(metric: str, label: str) -> dict[str, Any]:
            if not comparison_ready:
                return {
                    "available": False,
                    "direction": "insufficient_data",
                    "change_percent": None,
                    "commentary": (
                        f"Trend commentary for {label} will appear after daily snapshots "
                        "cover both comparison periods."
                    ),
                }

            previous_average = sum(item[metric] for item in previous) / len(previous)
            recent_average = sum(item[metric] for item in recent) / len(recent)
            if previous_average == 0:
                if recent_average == 0:
                    direction = "steady"
                    commentary = f"No {label} activity was detected in either comparison period."
                    change_percent = 0.0
                else:
                    direction = "rising"
                    commentary = (
                        f"{label.capitalize()} appeared in the latest period, averaging "
                        f"{recent_average:.1f} per day; the earlier period had none."
                    )
                    change_percent = None
            else:
                change_percent = round(
                    (recent_average - previous_average) / previous_average * 100, 1
                )
                if change_percent > 5:
                    direction = "rising"
                    commentary = (
                        f"{label.capitalize()} activity is up {change_percent:.1f}% compared with "
                        "the earlier period."
                    )
                elif change_percent < -5:
                    direction = "falling"
                    commentary = (
                        f"{label.capitalize()} activity is down {abs(change_percent):.1f}% compared "
                        "with the earlier period."
                    )
                else:
                    direction = "steady"
                    commentary = (
                        f"{label.capitalize()} activity is broadly steady ({change_percent:+.1f}% "
                        "compared with the earlier period)."
                    )

            return {
                "available": True,
                "direction": direction,
                "change_percent": change_percent,
                "previous_average_per_day": round(previous_average, 2),
                "recent_average_per_day": round(recent_average, 2),
                "commentary": commentary,
            }

        trend = summarize_trend("videos", "recordings")
        detection_trends = {
            "person_detections": summarize_trend("person_detections", "people detections"),
            "vehicle_detections": summarize_trend("vehicle_detections", "vehicle detections"),
            "other_detections": summarize_trend("other_detections", "other detections"),
        }

        weekday_names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
        weekday_averages = [
            weekday_counts[index] / weekday_observed_days[index]
            if weekday_observed_days[index] else 0.0
            for index in range(7)
        ]
        peak_weekday_average = max(weekday_averages, default=0.0)
        peak_hour = max(hourly, default=0)
        return {
            "period_days": days,
            "timezone": server_timezone_name(),
            "from_date": start_date,
            "to_date": end_date,
            "camera_id": camera_id,
            "cameras": cameras,
            "daily": [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"hourly", "hourly_detections"}
                }
                for item in daily
            ],
            "total_videos": total_videos,
            "average_daily_videos": (
                round(total_videos / observed_days, 2) if observed_days else 0.0
            ),
            "observed_days": observed_days,
            "average_duration_seconds": round(average_duration, 2),
            "category_event_counts": category_totals,
            "detection_totals": detection_totals,
            "hourly": hourly,
            "hourly_detections": hourly_detections,
            "weekday_videos": [
                {
                    "weekday": weekday_names[index],
                    "videos": count,
                    "observed_days": weekday_observed_days[index],
                    "average_videos": round(weekday_averages[index], 2),
                    "person_detections": weekday_detections["person_detections"][index],
                    "vehicle_detections": weekday_detections["vehicle_detections"][index],
                    "other_detections": weekday_detections["other_detections"][index],
                    "average_person_detections": round(
                        weekday_detections["person_detections"][index]
                        / weekday_observed_days[index], 2
                    ) if weekday_observed_days[index] else 0.0,
                    "average_vehicle_detections": round(
                        weekday_detections["vehicle_detections"][index]
                        / weekday_observed_days[index], 2
                    ) if weekday_observed_days[index] else 0.0,
                    "average_other_detections": round(
                        weekday_detections["other_detections"][index]
                        / weekday_observed_days[index], 2
                    ) if weekday_observed_days[index] else 0.0,
                }
                for index, count in enumerate(weekday_counts)
            ],
            "busiest_hours": [
                {"hour": hour, "videos": count}
                for hour, count in enumerate(hourly)
                if count and count == peak_hour
            ],
            "busiest_weekdays": [
                {
                    "weekday": weekday_names[index],
                    "videos": count,
                    "average_videos": round(weekday_averages[index], 2),
                }
                for index, count in enumerate(weekday_counts)
                if peak_weekday_average > 0
                and weekday_averages[index] == peak_weekday_average
            ],
            "trend": trend,
            "detection_trends": detection_trends,
            "metric_note": (
                "Recording counts indicate detected activity, not a complete count "
                "of passing vehicles or people."
            ),
        }

    @staticmethod
    def _time_bounds(date: str, time_range: tuple[int, int]) -> tuple[str, str]:
        start, end = time_range
        start_date = datetime.strptime(date, "%Y-%m-%d")
        start_time = start_date + timedelta(minutes=start)
        end_time = start_date + timedelta(minutes=end)
        return (
            start_time.strftime("%Y-%m-%d %H:%M:%S"),
            end_time.strftime("%Y-%m-%d %H:%M:%S"),
        )

    def next_pending_overlay(self) -> dict[str, Any] | None:
        """The oldest event whose clip is still waiting for detection boxes."""
        with self.connect() as connection:
            row = connection.execute(
                "SELECT id, camera_id, video_path, duration FROM events "
                "WHERE overlay_state = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def set_overlay_state(self, event_id: int, state: str) -> None:
        with self.connect() as connection:
            connection.execute("UPDATE events SET overlay_state = ? WHERE id = ?", (state, event_id))

    def overlay_counts(self) -> dict[str, int]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT overlay_state, COUNT(*) AS count FROM events "
                "WHERE overlay_state IN ('pending', 'failed') GROUP BY overlay_state"
            ).fetchall()
        counts = {row["overlay_state"]: row["count"] for row in rows}
        return {"pending": counts.get("pending", 0), "failed": counts.get("failed", 0)}

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return None
            event = dict(row)
            event["classes"] = json.loads(event.pop("classes_json"))
            return event

    def analytics_recordings(
        self,
        *,
        from_time: str | None = None,
        to_time: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        hour: int | None = None,
        bin_index: int | None = None,
        camera_id: str | None = None,
        categories: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        conditions = []
        parameters: tuple[Any, ...] = ()
        if from_time is not None and to_time is not None:
            conditions.extend((
                "datetime(history.detected_at) >= datetime(?)",
                "datetime(history.detected_at) < datetime(?)",
            ))
            parameters = (*parameters, from_time, to_time)
        elif from_date is not None and to_date is not None and hour is not None:
            conditions.extend((
                "date(history.detected_at, 'localtime') >= ?",
                "date(history.detected_at, 'localtime') <= ?",
                "CAST(strftime('%H', datetime(history.detected_at, 'localtime')) AS INTEGER) = ?",
            ))
            parameters = (*parameters, from_date, to_date, hour)
        elif from_date is not None and bin_index is not None:
            conditions.extend((
                "date(history.detected_at, 'localtime') = ?",
                "(CAST(strftime('%H', datetime(history.detected_at, 'localtime')) AS INTEGER) * 2 "
                "+ CAST(CAST(strftime('%M', datetime(history.detected_at, 'localtime')) AS INTEGER) / 30 AS INTEGER)) = ?",
            ))
            parameters = (*parameters, from_date, bin_index)
        else:
            raise ValueError("A time range or date range and local hour are required.")

        if camera_id is not None:
            conditions.append("history.camera_id = ?")
            parameters = (*parameters, camera_id)
        category_columns = {
            "persons": "history.persons",
            "vehicles": "history.vehicles",
            "animals": "history.animals",
        }
        if categories:
            conditions.append("(" + " OR ".join(
                f"{category_columns[category]} > 0" for category in categories
            ) + ")")
        where = " AND ".join(conditions)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT history.id, history.camera_id, history.camera_name,
                       history.detected_at, history.duration, history.persons,
                       history.vehicles, history.animals, history.video_path,
                       CASE WHEN current.id IS NULL THEN 0 ELSE 1 END AS active
                FROM analytics_event_history AS history
                LEFT JOIN events AS current ON current.id = history.id
                WHERE {where}
                ORDER BY history.detected_at DESC, history.id DESC
                """,
                parameters,
            ).fetchall()
            return [dict(row) for row in rows]

    def analytics_day_activity(
        self, date: str, camera_id: str | None = None
    ) -> dict[str, Any]:
        conditions = ["date(detected_at, 'localtime') = ?"]
        parameters: tuple[Any, ...] = (date,)
        if camera_id is not None:
            conditions.append("camera_id = ?")
            parameters = (*parameters, camera_id)
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT
                    CAST(strftime('%H', datetime(detected_at, 'localtime')) AS INTEGER) * 2
                        + CAST(CAST(strftime('%M', datetime(detected_at, 'localtime')) AS INTEGER) / 30 AS INTEGER)
                        AS time_bin,
                    COUNT(*) AS videos,
                    SUM(CASE WHEN persons > 0 THEN 1 ELSE 0 END) AS persons,
                    SUM(CASE WHEN vehicles > 0 THEN 1 ELSE 0 END) AS vehicles,
                    SUM(CASE WHEN animals > 0 THEN 1 ELSE 0 END) AS animals
                FROM analytics_event_history
                WHERE {" AND ".join(conditions)}
                GROUP BY time_bin
                """,
                parameters,
            ).fetchall()
        activity = {
            "date": date,
            "timezone": server_timezone_name(),
            "bins": [0] * 48,
            "person_bins": [0] * 48,
            "vehicle_bins": [0] * 48,
            "other_bins": [0] * 48,
        }
        for row in rows:
            index = row["time_bin"]
            activity["bins"][index] = row["videos"]
            activity["person_bins"][index] = row["persons"]
            activity["vehicle_bins"][index] = row["vehicles"]
            activity["other_bins"][index] = row["animals"]
        return activity

    def remove_oldest_event(self, older_than: str | None = None) -> dict[str, Any] | None:
        """Remove the oldest event (optionally only if detected before ``older_than``)."""
        with self.connect() as connection:
            row = connection.execute(
                f"""
                SELECT id, camera_id, camera_name, detected_at, duration, video_path,
                       thumbnail_path, persons, vehicles, animals
                FROM events
                {"WHERE detected_at < ?" if older_than else ""}
                ORDER BY detected_at ASC, id ASC
                LIMIT 1
                """,
                (older_than,) if older_than else (),
            ).fetchone()
            if row is None:
                return None
            connection.execute(
                """
                INSERT OR IGNORE INTO analytics_event_history (
                    id, camera_id, camera_name, detected_at, duration, video_path,
                    persons, vehicles, animals
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"], row["camera_id"], row["camera_name"], row["detected_at"],
                    row["duration"], row["video_path"], row["persons"], row["vehicles"],
                    row["animals"],
                ),
            )
            connection.execute("DELETE FROM events WHERE id = ?", (row["id"],))
            return dict(row)

    def load_cleanup_settings(self) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'disk_cleanup'"
            ).fetchone()
        stored = json.loads(row["value"]) if row else {}
        return {**DEFAULT_CLEANUP_SETTINGS, **stored}

    def save_cleanup_settings(self, settings: dict[str, Any]) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO app_settings(key, value) VALUES ('disk_cleanup', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(settings),),
            )

    _CLEANUP_RUN_COLUMNS = (
        "started_at", "finished_at", "trigger", "status", "reason", "error",
        "events_removed", "files_removed", "bytes_freed", "total_bytes",
        "used_bytes_before", "used_bytes_after", "used_percent_before", "used_percent_after",
        "threshold_percent", "target_percent", "max_age_days", "duration_seconds",
        "snapshots_removed",
    )

    def record_cleanup_run(self, run: dict[str, Any]) -> int:
        columns = self._CLEANUP_RUN_COLUMNS
        with self.connect() as connection:
            cursor = connection.execute(
                f"INSERT INTO cleanup_runs ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(run.get(column, 0 if column == "snapshots_removed" else None) for column in columns),
            )
            # Keep the history bounded: the hourly job adds ~24 rows a day.
            connection.execute(
                """
                DELETE FROM cleanup_runs WHERE id NOT IN (
                    SELECT id FROM cleanup_runs ORDER BY id DESC LIMIT ?
                )
                """,
                (CLEANUP_HISTORY_LIMIT,),
            )
            return int(cursor.lastrowid)

    def list_cleanup_runs(self, limit: int = 20, removals_only: bool = False) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, {', '.join(self._CLEANUP_RUN_COLUMNS)}
                FROM cleanup_runs
                {"WHERE events_removed > 0" if removals_only else ""}
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def load_snapshot_settings(self) -> dict[str, Any]:
        from surveillance.snapshots import DEFAULT_SNAPSHOT_SETTINGS

        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = 'timeline_snapshots'"
            ).fetchone()
        return {**DEFAULT_SNAPSHOT_SETTINGS, **(json.loads(row["value"]) if row else {})}

    def save_snapshot_settings(self, settings: dict[str, Any]) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO app_settings(key, value) VALUES ('timeline_snapshots', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(settings),),
            )

    def events_in_range(self, camera_id: str, start: str, end: str) -> list[dict[str, Any]]:
        """Retained recordings for a camera whose clip overlaps [start, end] (ISO UTC strings)."""
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, camera_id, camera_name, detected_at, clip_start, clip_end, duration,
                       persons, vehicles, animals
                FROM events
                WHERE camera_id = ?
                  -- Clips are at most a few minutes long; this window keeps the index useful.
                  AND detected_at BETWEEN strftime('%Y-%m-%dT%H:%M:%SZ', ?, '-1 hour')
                                      AND strftime('%Y-%m-%dT%H:%M:%SZ', ?, '+1 hour')
                  AND julianday(clip_start) < julianday(?)
                  AND julianday(clip_end) > julianday(?)
                ORDER BY clip_start, id
                """,
                (camera_id, start, end, end, start),
            ).fetchall()
        return [dict(row) for row in rows]

    def oldest_event_time(self) -> float | None:
        """Epoch seconds of the oldest retained recording, or None."""
        with self.connect() as connection:
            row = connection.execute(
                "SELECT (julianday(MIN(detected_at)) - 2440587.5) * 86400 AS ts FROM events"
            ).fetchone()
        return row["ts"] if row and row["ts"] is not None else None

    def latest_event_times(self) -> dict[str, float]:
        """Epoch seconds of each camera's most recent saved recording."""
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT camera_id, (julianday(MAX(detected_at)) - 2440587.5) * 86400 AS ts "
                "FROM events GROUP BY camera_id"
            ).fetchall()
        return {row["camera_id"]: row["ts"] for row in rows if row["ts"] is not None}
