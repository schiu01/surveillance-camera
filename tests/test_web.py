import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import Mock, patch

from flask import Flask

from surveillance.config import Settings
from surveillance.database import EventDatabase
from surveillance import web as web_module
from surveillance.web import LoginThrottle, web


def local_datetime(timestamp: str | datetime) -> datetime:
    value = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else timestamp
    return value.astimezone()


class FakeService:
    class Worker:
        @staticmethod
        def get_frame():
            return b"jpeg-frame"

    def __init__(self):
        # Per-instance workers: tests replace get_frame, which must not leak into later tests.
        self.workers = {"front": self.Worker()}

    @staticmethod
    def camera_list():
        return [{"id": "front", "name": "Front Door", "state": "connected"}]


class WebRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary_directory.name)
        self.database = EventDatabase(self.storage / "events.sqlite3")
        self.app = Flask(
            __name__,
            template_folder=str(Path(__file__).parents[1] / "templates"),
            static_folder=str(Path(__file__).parents[1] / "static"),
            static_url_path="/surveillance-camera/static",
        )
        self.app.config["SECRET_KEY"] = "test-secret"
        settings = Settings(
            cameras=(),
            storage_dir=self.storage,
            database_path=self.storage / "events.sqlite3",
            model_path="yolov8n.pt",
            yolo_confidence=0.75,
            secret_key="test-secret",
            app_username="admin",
            app_password="pässword",
            capture_fps=8,
            inference_interval=0.5,
            motion_threshold=0.015,
            event_max_seconds=25,
            event_absence_seconds=3,
            audio_enabled=True,
            ffmpeg_path="ffmpeg",
        )
        self.database.initialize_configuration(
            {
                "model_path": settings.model_path,
                "yolo_confidence": settings.yolo_confidence,
                "capture_fps": settings.capture_fps,
                "inference_interval": settings.inference_interval,
                "motion_threshold": settings.motion_threshold,
                "event_max_seconds": settings.event_max_seconds,
                "event_absence_seconds": settings.event_absence_seconds,
                "audio_enabled": settings.audio_enabled,
                "ffmpeg_path": settings.ffmpeg_path,
            },
            [{
                "id": "front",
                "name": "Front Door",
                "host": "192.0.2.10",
                "port": 554,
                "username": "camera-user",
                "password": "do-not-return",
                "path": "/stream",
            }],
        )
        self.app.extensions["surveillance_settings"] = settings.with_persisted_configuration(
            self.database.load_configuration()
        )
        self.app.extensions["surveillance_database"] = self.database
        self.app.extensions["surveillance_service"] = FakeService()
        self.app.register_blueprint(web)
        self.client = self.app.test_client()
        throttle = patch.object(web_module, "login_throttle", LoginThrottle())
        throttle.start()
        self.addCleanup(throttle.stop)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def failed_login(self, address="203.0.113.5"):
        return self.client.post(
            "/surveillance-camera/login", data={"username": "admin", "password": "wrong"},
            headers={"X-Real-IP": address},
        )

    def test_repeated_failed_logins_are_refused_for_that_address_only(self):
        for _ in range(web_module.LOGIN_MAX_FAILURES):
            self.assertEqual(self.failed_login().status_code, 401)
        refused = self.client.post(
            "/surveillance-camera/login", data={"username": "admin", "password": "pässword"},
            headers={"X-Real-IP": "203.0.113.5"},
        )
        self.assertEqual(refused.status_code, 429)  # even the right password, for now
        self.assertGreater(int(refused.headers["Retry-After"]), 0)
        other = self.client.post(
            "/surveillance-camera/login", data={"username": "admin", "password": "pässword"},
            headers={"X-Real-IP": "203.0.113.6"},
        )
        self.assertEqual(other.status_code, 302)

    def test_forwarded_address_is_trusted_only_from_the_local_proxy(self):
        for index in range(web_module.LOGIN_MAX_FAILURES):
            # A client reaching the app directly cannot spread failures over fake addresses.
            self.client.post(
                "/surveillance-camera/login", data={"username": "admin", "password": "wrong"},
                headers={"X-Real-IP": f"198.51.100.{index}"},
                environ_base={"REMOTE_ADDR": "192.0.2.99"},
            )
        response = self.client.post(
            "/surveillance-camera/login", data={"username": "admin", "password": "pässword"},
            environ_base={"REMOTE_ADDR": "192.0.2.99"},
        )
        self.assertEqual(response.status_code, 429)

    def configuration_payload(self, **settings):
        values = {
            "model_path": "yolov8n.pt", "yolo_confidence": 0.75, "capture_fps": 8,
            "inference_interval": 0.5, "motion_threshold": 0.015, "event_max_seconds": 25,
            "event_absence_seconds": 3, "audio_enabled": True, "ffmpeg_path": "ffmpeg",
        }
        values.update(settings)
        return {"settings": values, "cameras": [{
            "id": "front", "name": "Front Door", "host": "192.0.2.10", "port": 554,
            "username": "camera-user", "password": "", "path": "/stream",
        }]}

    def test_configuration_cannot_point_ffmpeg_or_the_model_at_other_files(self):
        self.login()
        for settings in (
            {"ffmpeg_path": "/bin/sh"},
            {"ffmpeg_path": "python3"},
            {"model_path": "/etc/passwd.pt"},
            {"model_path": "../outside.pt"},
            {"model_path": str(self.storage / "evil.pt")},
            {"model_path": "notes.txt"},
        ):
            with self.subTest(settings):
                response = self.client.put(
                    "/surveillance-camera/api/configuration",
                    json=self.configuration_payload(**settings),
                    headers={"X-CSRF-Token": "test-csrf"},
                )
                self.assertEqual(response.status_code, 400)
        unchanged = self.client.put(
            "/surveillance-camera/api/configuration", json=self.configuration_payload(),
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(unchanged.status_code, 200)

    def test_api_requires_login_and_login_accepts_unicode_password(self):
        self.assertEqual(self.client.get("/surveillance-camera/api/dates").status_code, 401)
        response = self.client.post(
            "/surveillance-camera/login", data={"username": "admin", "password": "pässword"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/surveillance-camera/api/cameras").json[0]["id"], "front")

    def login(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"

    def test_health_api_requires_login(self):
        self.assertEqual(self.client.get("/surveillance-camera/api/health").status_code, 401)

    def test_health_page_and_api_report_checks(self):
        self.login()
        self.assertEqual(self.client.get("/surveillance-camera/health").status_code, 200)
        with patch("surveillance.health._probe_gpu", return_value={"installed": False, "available": False, "error": "x"}):
            response = self.client.get("/surveillance-camera/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertIn(response.json["status"], {"ok", "warning", "error"})
        keys = {check["key"] for check in response.json["checks"]}
        self.assertTrue({"detection", "gpu", "recording", "cameras", "storage", "process"} <= keys)

    def test_overview_shows_cpu_notice_only_when_detection_is_on_cpu(self):
        self.login()
        service = self.app.extensions["surveillance_service"]
        service.detector = Mock()
        service.detector.status.return_value = {
            "device": "cpu", "using_gpu": False, "gpu_name": None,
            "cpu_reason": "PyTorch cannot reach an NVIDIA GPU.",
            "inference_count": 0, "last_inference_at": None, "average_inference_ms": None,
        }
        page = self.client.get("/surveillance-camera/").get_data(as_text=True)
        self.assertIn('class="health-notice warning"', page)
        self.assertIn("PyTorch cannot reach an NVIDIA GPU.", page)

        service.detector.status.return_value = dict(
            service.detector.status.return_value, device="cuda:0", using_gpu=True, cpu_reason=None,
        )
        page = self.client.get("/surveillance-camera/").get_data(as_text=True)
        self.assertIn('class="health-notice warning hidden"', page)

    def test_configuration_api_hides_password_and_saves_runtime_values(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        response = self.client.get("/surveillance-camera/api/configuration")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("password", response.json["cameras"][0])
        self.assertTrue(response.json["cameras"][0]["password_set"])
        self.assertFalse(response.json["whatsapp_notifications"]["enabled"])

        payload = {
            "settings": {
                "model_path": "yolov8s.pt",
                "yolo_confidence": 0.8,
                "capture_fps": 10,
                "inference_interval": 0.4,
                "motion_threshold": 0.02,
                "event_max_seconds": 20,
                "event_absence_seconds": 4,
                "audio_enabled": False,
                "ffmpeg_path": "ffmpeg",
            },
            "cameras": [{
                "id": "front",
                "name": "Entry Camera",
                "host": "192.0.2.10",
                "port": 554,
                "username": "camera-user",
                "password": "",
                "path": "/stream",
            }],
        }
        rejected = self.client.put(
            "/surveillance-camera/api/configuration", json=payload
        )
        self.assertEqual(rejected.status_code, 403)

        saved = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(saved.json["restart_required"])
        stored = self.database.load_configuration()
        self.assertEqual(stored["settings"]["model_path"], "yolov8s.pt")
        self.assertEqual(stored["settings"]["event_absence_seconds"], 4)
        self.assertEqual(stored["settings"]["audio_enabled"], False)
        self.assertEqual(stored["cameras"][0]["name"], "Entry Camera")
        self.assertEqual(stored["cameras"][0]["password"], "do-not-return")

    def test_configuration_page_includes_smtp_and_camera_alert_controls(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        response = self.client.get("/surveillance-camera/configuration")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"SMTP delivery", response.data)
        self.assertIn(b"Wait after object disappears (seconds)", response.data)
        self.assertIn(b"WhatsApp Web", response.data)
        self.assertIn(b"Notification schedule", response.data)
        self.assertIn(b"Server local time", response.data)
        self.assertIn(b"Allow night hours (9 PM", response.data)
        self.assertIn(b"Allow morning hours (7", response.data)
        self.assertIn(b"Send test message", response.data)
        self.assertIn(b"rectangular hot zone", response.data)
        self.assertIn(b"bounding box overlapping the zone", response.data)
        script = self.client.get("/surveillance-camera/static/configuration.js")
        self.assertIn(b"Motion alert rules", script.data)
        self.assertIn(b"Record detected animal movement", script.data)
        self.assertIn(b"record_animal", script.data)
        self.assertIn(b"Bounding box intersects hot zone", script.data)
        self.assertIn(b"Hot-zone left (X1, %)", script.data)
        self.assertIn(b"data-boundary-zone", script.data)
        self.assertIn(b'"range"', script.data)
        self.assertIn(b"/api/cameras/${encodeURIComponent(cameraId)}/snapshot", script.data)
        self.assertIn(b"Number(value(\"hot_zone_x1\").value)", script.data)
        self.assertIn(b"Moving lower-right", script.data)
        self.assertIn(b"readNotificationSchedule", script.data)
        self.assertIn(b"allowScheduleHours([21, 22, 23, 0, 1, 2, 3, 4, 5])", script.data)
        self.assertIn(b"allowScheduleHours([7, 8, 9, 10, 11])", script.data)
        self.assertIn(b"/api/notifications/whatsapp/test", script.data)
        script.close()
        overview_script = self.client.get("/surveillance-camera/static/app.js")
        self.assertIn(b"notification-status-icon notification-sent", overview_script.data)
        self.assertIn(b"notification-status-icon notification-not-sent", overview_script.data)
        self.assertIn(b"notification not sent", overview_script.data)
        overview_script.close()

    def test_configuration_api_rejects_invalid_settings(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        response = self.client.put(
            "/surveillance-camera/api/configuration",
            json={
                "settings": {
                    "model_path": "model.pt",
                    "yolo_confidence": 2,
                    "capture_fps": 8,
                    "inference_interval": 0.5,
                    "motion_threshold": 0.015,
                    "event_max_seconds": 25,
                    "event_absence_seconds": 3,
                    "audio_enabled": True,
                    "ffmpeg_path": "ffmpeg",
                },
                "cameras": [],
            },
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(response.status_code, 400)

    def test_configuration_api_persists_alert_rules_and_never_returns_smtp_password(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        notification_service = Mock()
        self.app.extensions["surveillance_service"].notifications = notification_service
        payload = {
            "settings": {
                "model_path": "yolov8n.pt",
                "yolo_confidence": 0.75,
                "capture_fps": 8,
                "inference_interval": 0.5,
                "motion_threshold": 0.015,
                "event_max_seconds": 25,
                "event_absence_seconds": 3,
                "audio_enabled": True,
                "ffmpeg_path": "ffmpeg",
            },
            "cameras": [{
                "id": "front",
                "name": "Front Door",
                "host": "192.0.2.10",
                "port": 554,
                "username": "camera-user",
                "password": "",
                "path": "/stream",
            }],
            "email_notifications": {
                "enabled": True,
                "smtp_host": "mail.example.test",
                "smtp_port": 587,
                "security": "starttls",
                "username": "alerts",
                "password": "smtp-secret",
                "from_email": "camera@example.test",
                "to_email": "owner@example.test",
                "cooldown_minutes": 60,
            },
            "whatsapp_notifications": {
                "enabled": True,
                "phone_number": "+14155552671",
            },
            "notification_schedule": {
                "timezone": "local",
                "hours_by_weekday": {
                    str(day): ([1, 2, 20] if day == 0 else [])
                    for day in range(7)
                },
            },
            "camera_notification_preferences": [{
                "camera_id": "front",
                "notify_person": True,
                "notify_vehicle": False,
                "record_animal": False,
                "notify_towards_camera": True,
                "notify_lower_right": False,
                "towards_camera_y": 0.72,
                "hot_zone_x1": 20,
                "hot_zone_y1": 40,
                "hot_zone_x2": 80,
                "hot_zone_y2": 90,
            }],
        }
        saved = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(saved.status_code, 200)
        notification_service.reload_configuration.assert_called_once()
        stored = self.database.load_configuration()
        self.assertEqual(stored["email_notifications"]["password"], "smtp-secret")
        self.assertEqual(
            stored["whatsapp_notifications"],
            {
                "enabled": True,
                "phone_number": "+14155552671",
                "cooldown_minutes": 60,
            },
        )
        self.assertEqual(
            stored["notification_schedule"],
            payload["notification_schedule"],
        )
        self.assertEqual(
            stored["camera_notification_preferences"][0]["towards_camera_y"], 0.72
        )
        self.assertEqual(
            [
                stored["camera_notification_preferences"][0][key]
                for key in ("hot_zone_x1", "hot_zone_y1", "hot_zone_x2", "hot_zone_y2")
            ],
            [0.2, 0.4, 0.8, 0.9],
        )
        self.assertEqual(
            [
                self.client.get("/surveillance-camera/api/configuration").json[
                    "camera_notification_preferences"
                ][0][key]
                for key in ("hot_zone_x1", "hot_zone_y1", "hot_zone_x2", "hot_zone_y2")
            ],
            [20.0, 40.0, 80.0, 90.0],
        )

        payload["camera_notification_preferences"][0].update(
            hot_zone_x1=90,
            hot_zone_x2=20,
        )
        invalid_zone = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(invalid_zone.status_code, 400)
        payload["camera_notification_preferences"][0].update(
            hot_zone_x1=20,
            hot_zone_x2=80,
        )
        self.assertFalse(
            stored["camera_notification_preferences"][0]["record_animal"]
        )
        self.assertFalse(
            self.client.get("/surveillance-camera/api/configuration").json[
                "camera_notification_preferences"
            ][0]["record_animal"]
        )

        payload["email_notifications"]["password"] = ""
        resaved = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(resaved.status_code, 200)
        configuration = self.client.get("/surveillance-camera/api/configuration").json
        self.assertTrue(configuration["email_notifications"]["password_set"])
        self.assertNotIn("password", configuration["email_notifications"])
        self.assertEqual(
            self.database.load_configuration()["email_notifications"]["password"],
            "smtp-secret",
        )
        self.assertTrue(
            self.client.get("/surveillance-camera/api/configuration").json[
                "whatsapp_notifications"
            ]["enabled"]
        )
        self.assertEqual(
            self.client.get("/surveillance-camera/api/configuration").json[
                "notification_schedule"
            ],
            payload["notification_schedule"],
        )

        payload["notification_schedule"]["hours_by_weekday"]["0"] = [24]
        rejected_schedule = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(rejected_schedule.status_code, 400)

    def test_configuration_api_rejects_unknown_camera_notification_preferences(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        payload = {
            "settings": {
                "model_path": "yolov8n.pt",
                "yolo_confidence": 0.75,
                "capture_fps": 8,
                "inference_interval": 0.5,
                "motion_threshold": 0.015,
                "event_max_seconds": 25,
                "event_absence_seconds": 3,
                "audio_enabled": True,
                "ffmpeg_path": "ffmpeg",
            },
            "cameras": [],
            "camera_notification_preferences": [{
                "camera_id": "unconfigured",
                "notify_person": True,
            }],
        }
        response = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(response.status_code, 400)

    def test_configuration_api_requires_valid_whatsapp_recipient_when_enabled(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        payload = {
            "settings": {
                "model_path": "yolov8n.pt",
                "yolo_confidence": 0.75,
                "capture_fps": 8,
                "inference_interval": 0.5,
                "motion_threshold": 0.015,
                "event_max_seconds": 25,
                "event_absence_seconds": 3,
                "audio_enabled": True,
                "ffmpeg_path": "ffmpeg",
            },
            "cameras": [],
            "whatsapp_notifications": {
                "enabled": True,
                "phone_number": "555-0100",
            },
        }
        response = self.client.put(
            "/surveillance-camera/api/configuration",
            json=payload,
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(response.status_code, 400)

    def test_whatsapp_status_api_returns_pairing_state(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        with patch(
            "surveillance.web.get_whatsapp_bridge_status",
            return_value={
                "ready": False,
                "state": "qr",
                "qr_data_url": "data:image/png;base64,abc",
            },
        ):
            response = self.client.get(
                "/surveillance-camera/api/notifications/whatsapp/status"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["state"], "qr")

    def test_whatsapp_status_api_surfaces_unavailable_bridge(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        with patch(
            "surveillance.web.get_whatsapp_bridge_status",
            side_effect=RuntimeError("The WhatsApp Web bridge is not responding."),
        ):
            response = self.client.get(
                "/surveillance-camera/api/notifications/whatsapp/status"
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["state"], "unavailable")

    def test_whatsapp_test_message_uses_submitted_recipient(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        with patch("surveillance.web.send_whatsapp_message", return_value=True) as send:
            response = self.client.post(
                "/surveillance-camera/api/notifications/whatsapp/test",
                json={"phone_number": "+14155552671"},
                headers={"X-CSRF-Token": "test-csrf"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["sent"])
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], "+14155552671")
        self.assertIn("test message", send.call_args.args[1].lower())

    def test_whatsapp_test_message_rejects_invalid_recipient(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        with patch("surveillance.web.send_whatsapp_message") as send:
            response = self.client.post(
                "/surveillance-camera/api/notifications/whatsapp/test",
                json={"phone_number": "555-0100"},
                headers={"X-CSRF-Token": "test-csrf"},
            )

        self.assertEqual(response.status_code, 400)
        send.assert_not_called()

    def test_whatsapp_test_message_requires_csrf_token(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        with patch("surveillance.web.send_whatsapp_message") as send:
            response = self.client.post(
                "/surveillance-camera/api/notifications/whatsapp/test",
                json={"phone_number": "+14155552671"},
            )

        self.assertEqual(response.status_code, 403)
        send.assert_not_called()


    def test_restart_api_queues_only_fixed_systemd_unit(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        with patch("surveillance.web.subprocess.run") as run:
            response = self.client.post(
                "/surveillance-camera/api/system/restart",
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json["restart_queued"])
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/sudo", "-n", "/usr/bin/systemctl", "start", "--no-block",
                "surveillance-camera-restart.service",
            ],
        )
        self.assertTrue(run.call_args.kwargs["check"])

    def test_restart_stops_active_live_stream_generators(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"
        stream = self.client.get(
            "/surveillance-camera/live/front", buffered=False
        )
        iterator = iter(stream.response)
        first_frame = next(iterator)
        self.assertIn(b"jpeg-frame", first_frame)

        with patch("surveillance.web.subprocess.run") as run:
            restart = self.client.post(
                "/surveillance-camera/api/system/restart",
                headers={"X-CSRF-Token": "test-csrf"},
            )
        self.assertEqual(restart.status_code, 202)
        run.assert_called_once()
        with self.assertRaises(StopIteration):
            next(iterator)
        stream.close()
        self.assertEqual(self.app.extensions["live_streams"], set())

    def test_memory_api_reports_current_resident_usage(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        response = self.client.get("/surveillance-camera/api/system/memory")
        self.assertEqual(response.status_code, 200)
        self.assertGreater(response.json["rss_bytes"], 0)
        self.assertGreater(response.json["rss_megabytes"], 0)

    def test_rejects_invalid_date_filter(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        self.assertEqual(
            self.client.get("/surveillance-camera/api/events?date=not-a-date").status_code,
            400,
        )

    def test_events_api_returns_limited_page_and_rejects_invalid_limit(self):
        event = {
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": "2026-10-31T12:00:00+00:00",
            "clip_start": "2026-10-31T12:00:00+00:00",
            "clip_end": "2026-10-31T12:00:08+00:00",
            "duration": 8.0,
            "video_path": "front/event.mp4",
            "thumbnail_path": "front/event.jpg",
            "persons": 1,
            "vehicles": 0,
            "animals": 0,
            "classes": {"person": 1},
        }
        self.database.add_event(event)
        self.database.add_notification_delivery(
            "front",
            "2026-10-31T12:00:02Z",
            "whatsapp",
            "person",
            "hot_zone",
        )
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get(
            "/surveillance-camera/api/events?date=2026-10-31&limit=1"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["events"]), 1)
        self.assertEqual(response.json["total"], 1)
        self.assertFalse(response.json["has_more"])
        self.assertEqual(response.json["events"][0]["alert_channels"], ["whatsapp"])
        self.assertEqual(
            self.client.get(
                "/surveillance-camera/api/events?date=2026-10-31&limit=61"
            ).status_code,
            400,
        )

    def test_events_api_filters_categories_before_paginating(self):
        for minute in range(30):
            detected_at = f"2026-10-31T12:{minute:02}:00+00:00"
            self.database.add_event({
                "camera_id": "front",
                "camera_name": "Front Door",
                "detected_at": detected_at,
                "clip_start": detected_at,
                "clip_end": detected_at,
                "duration": 8.0,
                "video_path": f"front/event-{minute}.mp4",
                "thumbnail_path": f"front/event-{minute}.jpg",
                "persons": int(minute < 5),
                "vehicles": 0,
                "animals": 0,
                "classes": {},
            })
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get(
            "/surveillance-camera/api/events?date=2026-10-31&limit=3&category=persons"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["total"], 5)
        self.assertTrue(response.json["has_more"])
        self.assertEqual(len(response.json["events"]), 3)
        self.assertTrue(all(event["persons"] for event in response.json["events"]))
        self.assertEqual(
            self.client.get(
                "/surveillance-camera/api/events?date=2026-10-31&category=invalid"
            ).status_code,
            400,
        )

    def test_timeline_api_reports_half_hour_counts_and_time_filtering(self):
        for hour, minute, person_count in (
            (12, 0, 0), (12, 15, 1), (12, 30, 1), (13, 0, 0)
        ):
            detected_at = f"2026-10-31T{hour:02}:{minute:02}:00+00:00"
            local_time = local_datetime(detected_at)
            self.database.add_event({
                "camera_id": "front",
                "camera_name": "Front Door",
                "detected_at": detected_at,
                "clip_start": detected_at,
                "clip_end": detected_at,
                "duration": 8.0,
                "video_path": f"front/timeline-{hour}-{minute}.mp4",
                "thumbnail_path": f"front/timeline-{hour}-{minute}.jpg",
                "persons": person_count,
                "vehicles": 0,
                "animals": 0,
                "classes": {},
            })
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        timeline = self.client.get(
            f"/surveillance-camera/api/events/timeline?date={local_time.date()}&category=persons"
        )
        self.assertEqual(timeline.status_code, 200)
        self.assertEqual(timeline.json["bin_minutes"], 30)
        self.assertEqual(timeline.json["total"], 2)
        first_person_bin = local_datetime("2026-10-31T12:15:00+00:00")
        next_person_bin = local_datetime("2026-10-31T12:30:00+00:00")
        first_bin = first_person_bin.hour * 2 + first_person_bin.minute // 30
        second_bin = next_person_bin.hour * 2 + next_person_bin.minute // 30
        self.assertEqual(timeline.json["bins"][first_bin], 1)
        self.assertEqual(timeline.json["bins"][second_bin], 1)
        self.assertEqual(timeline.json["person_bins"][first_bin], 1)
        self.assertEqual(timeline.json["person_bins"][second_bin], 1)

        all_events_timeline = self.client.get(
            f"/surveillance-camera/api/events/timeline?date={local_time.date()}"
        )
        self.assertEqual(all_events_timeline.json["bins"][first_bin], 2)
        self.assertEqual(all_events_timeline.json["person_bins"][first_bin], 1)
        self.assertEqual(all_events_timeline.json["person_bins"][second_bin], 1)

        minute = first_person_bin.hour * 60 + first_person_bin.minute
        videos = self.client.get(
            f"/surveillance-camera/api/events?date={local_time.date()}"
            f"&from_minute={minute}&to_minute={minute + 15}"
        )
        self.assertEqual(videos.status_code, 200)
        self.assertEqual(videos.json["total"], 1)
        self.assertEqual(videos.json["events"][0]["detected_at"], "2026-10-31T12:15:00+00:00")
        self.assertEqual(
            self.client.get(
                "/surveillance-camera/api/events?date=2026-10-31"
                "&from_minute=800&to_minute=600"
            ).status_code,
            400,
        )

    def test_rolling_timeline_covers_48_hours_of_history_and_two_hour_ceiling(self):
        now = datetime.now(timezone.utc)
        start = now - timedelta(hours=48) + timedelta(minutes=1)
        end = now + timedelta(hours=2) - timedelta(minutes=1)
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get(
            "/surveillance-camera/api/events/timeline?"
            + urlencode({"from_time": start.isoformat(), "to_time": end.isoformat()})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["bins"]), 100)
        self.assertEqual(response.json["bin_minutes"], 30)

        too_far = now + timedelta(hours=3)
        rejected = self.client.get(
            "/surveillance-camera/api/events?"
            + urlencode({"from_time": now.isoformat(), "to_time": too_far.isoformat()})
        )
        self.assertEqual(rejected.status_code, 400)

    def test_camera_snapshot_requires_login_and_returns_latest_jpeg(self):
        self.assertEqual(
            self.client.get("/surveillance-camera/api/cameras/front/snapshot").status_code,
            401,
        )
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        snapshot = self.client.get("/surveillance-camera/api/cameras/front/snapshot")

        self.assertEqual(snapshot.status_code, 200)
        self.assertEqual(snapshot.mimetype, "image/jpeg")
        self.assertEqual(snapshot.data, b"jpeg-frame")
        self.assertEqual(snapshot.headers["Cache-Control"], "no-store")
        self.assertEqual(
            self.client.get("/surveillance-camera/api/cameras/missing/snapshot").status_code,
            404,
        )
        self.app.extensions["surveillance_service"].workers["front"].get_frame = lambda: None
        self.assertEqual(
            self.client.get("/surveillance-camera/api/cameras/front/snapshot").status_code,
            503,
        )

    def test_analytics_recordings_api_links_live_media_and_marks_purged_media(self):
        detected_at = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        video_directory = self.storage / "front"
        video_directory.mkdir()
        video_path = video_directory / "drilldown.mp4"
        video_path.write_bytes(b"video")
        event_id = self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at.isoformat(),
            "clip_start": detected_at.isoformat(),
            "clip_end": (detected_at + timedelta(seconds=8)).isoformat(),
            "duration": 8.0,
            "video_path": "front/drilldown.mp4",
            "thumbnail_path": "front/drilldown.jpg",
            "persons": 1,
            "vehicles": 0,
            "animals": 0,
            "classes": {},
        })
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        query = urlencode({
            "from_time": (detected_at - timedelta(minutes=1)).isoformat(),
            "to_time": (detected_at + timedelta(minutes=29)).isoformat(),
        })

        live_response = self.client.get(
            f"/surveillance-camera/api/analytics/recordings?{query}"
        )

        self.assertEqual(live_response.status_code, 200)
        live_recording = live_response.json["recordings"][0]
        self.assertEqual(live_recording["id"], event_id)
        self.assertEqual(live_recording["availability"], "available")
        self.assertIn(f"/media/{event_id}/video", live_recording["video_url"])

        self.database.remove_oldest_event()
        video_path.unlink()
        removed_response = self.client.get(
            f"/surveillance-camera/api/analytics/recordings?{query}"
        )

        self.assertEqual(removed_response.status_code, 200)
        removed_recording = removed_response.json["recordings"][0]
        self.assertEqual(removed_recording["availability"], "removed")
        self.assertIsNone(removed_recording["video_url"])

    def test_analytics_recordings_api_validates_histogram_parameters(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get(
            "/surveillance-camera/api/analytics/recordings"
            "?from_date=2026-10-30&to_date=2026-10-31&hour=24"
        )

        self.assertEqual(response.status_code, 400)

    def test_analytics_day_api_reports_half_hour_activity_and_validates_date(self):
        detected_at = datetime.now().astimezone().replace(
            hour=12, minute=15, second=0, microsecond=0
        ).astimezone(timezone.utc)
        self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at.isoformat(),
            "clip_start": detected_at.isoformat(),
            "clip_end": (detected_at + timedelta(seconds=8)).isoformat(),
            "duration": 8.0,
            "video_path": "front/activity.mp4",
            "thumbnail_path": "front/activity.jpg",
            "persons": 1,
            "vehicles": 0,
            "animals": 0,
            "classes": {},
        })
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        local_time = detected_at.astimezone()
        response = self.client.get(
            "/surveillance-camera/api/analytics/day"
            f"?date={local_time.date()}&camera_id=front"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["bins"]), 48)
        bin_index = local_time.hour * 2 + local_time.minute // 30
        self.assertEqual(response.json["bins"][bin_index], 1)
        self.assertEqual(response.json["person_bins"][bin_index], 1)
        self.assertEqual(
            self.client.get(
                "/surveillance-camera/api/analytics/day?date=2999-01-01"
            ).status_code,
            400,
        )

    def test_analytics_recordings_api_supports_local_half_hour_drillthrough(self):
        detected_at = datetime.now().astimezone().replace(
            hour=12, minute=45, second=0, microsecond=0
        ).astimezone(timezone.utc)
        event_id = self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at.isoformat(),
            "clip_start": detected_at.isoformat(),
            "clip_end": detected_at.isoformat(),
            "duration": 8,
            "video_path": "front/local-bin.mp4",
            "thumbnail_path": "front/local-bin.jpg",
            "persons": 1,
            "vehicles": 0,
            "animals": 0,
            "classes": {},
        })
        local_time = detected_at.astimezone()
        bin_index = local_time.hour * 2 + local_time.minute // 30
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get(
            "/surveillance-camera/api/analytics/recordings"
            f"?local_date={local_time.date()}&bin_index={bin_index}&category=persons"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json["recordings"]], [event_id])

    def test_statistics_api_reports_busy_periods(self):
        detected_at = "2026-10-30T08:10:00+00:00"
        self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at,
            "clip_start": detected_at,
            "clip_end": detected_at,
            "duration": 8,
            "video_path": "front/stats.mp4",
            "thumbnail_path": "front/stats.jpg",
            "persons": 1,
            "vehicles": 0,
            "animals": 0,
            "classes": {},
        })
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        response = self.client.get("/surveillance-camera/api/statistics")

        self.assertEqual(response.status_code, 200)
        local_time = local_datetime(detected_at)
        self.assertEqual(
            response.json["busiest_hours"],
            [{"hour": local_time.hour, "videos": 1}],
        )
        self.assertEqual(
            response.json["busiest_weekdays"],
            [{"weekday": local_time.strftime("%A"), "videos": 1}],
        )

    def test_analytics_page_and_api_are_authenticated_and_filterable(self):
        detected_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.database.add_event({
            "camera_id": "front",
            "camera_name": "Front Door",
            "detected_at": detected_at,
            "clip_start": detected_at,
            "clip_end": detected_at,
            "duration": 8,
            "video_path": "front/analytics-event.mp4",
            "thumbnail_path": "front/analytics-event.jpg",
            "persons": 1,
            "vehicles": 1,
            "animals": 0,
            "classes": {},
        })

        self.assertEqual(self.client.get("/surveillance-camera/analytics").status_code, 302)
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        page = self.client.get("/surveillance-camera/analytics")
        response = self.client.get(
            "/surveillance-camera/api/analytics?days=7&camera_id=front"
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Street activity analytics", page.data)
        self.assertIn(b"Analytics</a>", page.data)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["camera_id"], "front")
        self.assertEqual(response.json["total_videos"], 1)
        self.assertEqual(response.json["category_event_counts"]["vehicles"], 1)
        self.assertEqual(response.json["detection_totals"]["person_detections"], 1)
        self.assertEqual(response.json["detection_totals"]["vehicle_detections"], 1)
        self.assertEqual(
            self.client.get("/surveillance-camera/api/analytics?days=14").status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/surveillance-camera/api/analytics?days=7&camera_id=unknown"
            ).status_code,
            400,
        )

    def test_live_stream_keeps_flask_context_during_iteration(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        response = self.client.get("/surveillance-camera/live/front", buffered=False)
        try:
            first_frame = next(response.response)
        finally:
            response.close()
        self.assertIn(b"jpeg-frame", first_frame)

    def _stitched_service(self):
        import cv2
        import numpy as np

        frame = cv2.imencode(".jpg", np.zeros((90, 160, 3), dtype=np.uint8))[1].tobytes()

        class Worker:
            def __init__(self, jpeg):
                self.jpeg = jpeg

            def get_frame(self):
                return self.jpeg

        service = Mock()
        service.workers = {"front": Worker(frame), "back": Worker(None)}
        service.camera_list.return_value = [
            {"id": "front", "name": "Front Door", "state": "connected"},
            {"id": "back", "name": "Back Yard", "state": "disconnected"},
        ]
        self.app.extensions["surveillance_service"] = service
        return service

    def test_stitched_snapshot_combines_selected_cameras(self):
        import cv2
        import numpy as np

        self.assertEqual(
            self.client.get("/surveillance-camera/api/live-stitched/snapshot").status_code, 401
        )
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        service = self._stitched_service()

        response = self.client.get(
            "/surveillance-camera/api/live-stitched/snapshot"
            "?camera=front&camera=back&layout=horizontal&width=1280"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        image = cv2.imdecode(np.frombuffer(response.data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (360, 1280, 3))

        everything = self.client.get("/surveillance-camera/api/live-stitched/snapshot?width=640")
        self.assertEqual(everything.status_code, 200)

        service.workers["front"].jpeg = None
        self.assertEqual(
            self.client.get("/surveillance-camera/api/live-stitched/snapshot").status_code, 503
        )

    def test_stitched_view_rejects_invalid_parameters(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        self._stitched_service()
        base = "/surveillance-camera/api/live-stitched/snapshot"
        self.assertEqual(self.client.get(f"{base}?camera=missing").status_code, 404)
        self.assertEqual(self.client.get(f"{base}?layout=diagonal").status_code, 400)
        self.assertEqual(self.client.get(f"{base}?width=wide").status_code, 400)
        self.assertEqual(self.client.get(f"{base}?width=10").status_code, 400)
        too_many = "&".join(f"camera=c{index}" for index in range(17))
        self.assertEqual(self.client.get(f"{base}?{too_many}").status_code, 400)

    def test_stitched_live_stream_yields_mjpeg_frames(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        self._stitched_service()
        response = self.client.get(
            "/surveillance-camera/live-stitched?camera=front,back", buffered=False
        )
        try:
            self.assertEqual(response.mimetype, "multipart/x-mixed-replace")
            first_frame = next(response.response)
        finally:
            response.close()
        self.assertTrue(first_frame.startswith(b"--frame\r\nContent-Type: image/jpeg"))
        self.assertIn(b"\xff\xd8", first_frame)
        self.assertEqual(self.app.extensions["live_streams"], set())

    def _configuration_payload(self, **extra):
        return {
            "settings": {
                "model_path": "yolov8n.pt", "yolo_confidence": 0.75, "capture_fps": 8,
                "inference_interval": 0.5, "motion_threshold": 0.015, "event_max_seconds": 25,
                "event_absence_seconds": 3, "audio_enabled": True, "ffmpeg_path": "ffmpeg",
            },
            "cameras": [{
                "id": "front", "name": "Front Door", "host": "192.0.2.10", "port": 554,
                "username": "camera-user", "password": "", "path": "/stream",
            }],
            **extra,
        }

    def _login_with_csrf(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
            session["csrf_token"] = "test-csrf"

    def test_configuration_api_saves_capture_settings_and_reloads_workers(self):
        self._login_with_csrf()
        service = self.app.extensions["surveillance_service"]
        service.reload_capture_settings = Mock()
        defaults = self.client.get("/surveillance-camera/api/configuration").json
        self.assertEqual(defaults["camera_capture_settings"]["front"]["rotation"], 0)
        self.assertEqual(defaults["camera_capture_settings"]["front"]["recording"]["mode"], "always")

        capture = {
            "rotation": 180,
            "straighten": -3.25,
            "recording": {"mode": "inactive_during", "windows": [
                {"start": "09:00", "end": "17:00", "days": [4, 0, 1, 2, 3]},
            ]},
            "motion": {"mode": "active_during", "windows": [
                {"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4, 5, 6]},
            ]},
        }
        saved = self.client.put(
            "/surveillance-camera/api/configuration",
            json=self._configuration_payload(camera_capture_settings={"front": capture}),
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(saved.status_code, 200, saved.json)
        service.reload_capture_settings.assert_called_once()
        stored = self.client.get("/surveillance-camera/api/configuration").json["camera_capture_settings"]["front"]
        self.assertEqual(stored["rotation"], 180)
        self.assertEqual(stored["straighten"], -3.2)
        self.assertEqual(stored["recording"]["windows"][0]["days"], [0, 1, 2, 3, 4])
        self.assertEqual(stored["motion"]["mode"], "active_during")

        # Saving without capture settings keeps what is stored.
        self.client.put(
            "/surveillance-camera/api/configuration",
            json=self._configuration_payload(),
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(self.database.load_configuration()["camera_capture_settings"]["front"]["rotation"], 180)

    def test_configuration_api_rejects_invalid_capture_settings(self):
        self._login_with_csrf()
        for capture in (
            {"unknown": {}},
            {"front": {"rotation": 45}},
            {"front": {"recording": {"mode": "active_during", "windows": []}}},
            {"front": {"motion": {"mode": "active_during", "windows": [{"start": "25:00", "end": "01:00", "days": [0]}]}}},
            ["front"],
        ):
            with self.subTest(capture=capture):
                response = self.client.put(
                    "/surveillance-camera/api/configuration",
                    json=self._configuration_payload(camera_capture_settings=capture),
                    headers={"X-CSRF-Token": "test-csrf"},
                )
                self.assertEqual(response.status_code, 400)

    def _layout(self, **overrides):
        return {
            "id": "porch", "name": "Porch panorama", "width": 1280, "height": 360, "show_labels": True,
            "tiles": [
                {"camera_id": "front", "x": 0, "y": 0, "width": 0.5, "height": 1, "crop": [0, 0, 0.5, 1], "fit": "cover"},
            ],
            **overrides,
        }

    def test_stitch_layouts_api_saves_previews_and_streams_custom_layouts(self):
        import cv2
        import numpy as np

        self.assertEqual(self.client.get("/surveillance-camera/api/stitch-layouts").status_code, 401)
        self._login_with_csrf()
        self.assertEqual(self.client.get("/surveillance-camera/api/stitch-layouts").json, {"layouts": []})
        self.assertEqual(
            self.client.put("/surveillance-camera/api/stitch-layouts", json={"layouts": []}).status_code, 403
        )
        saved = self.client.put(
            "/surveillance-camera/api/stitch-layouts",
            json={"layouts": [self._layout()]},
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertEqual(self.client.get("/surveillance-camera/api/stitch-layouts").json["layouts"][0]["name"], "Porch panorama")
        # Layouts are kept out of the runtime settings used at startup.
        self.assertNotIn("stitch_layouts", self.database.load_configuration()["settings"])

        rejected = self.client.put(
            "/surveillance-camera/api/stitch-layouts",
            json={"layouts": [self._layout(tiles=[{"camera_id": "ghost", "x": 0, "y": 0, "width": 1, "height": 1}])]},
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(rejected.status_code, 400)

        self._stitched_service()
        preview = self.client.post(
            "/surveillance-camera/api/stitch-layouts/preview",
            json=self._layout(width=640, height=360),
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(preview.status_code, 200)
        image = cv2.imdecode(np.frombuffer(preview.data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (360, 640, 3))

        snapshot = self.client.get("/surveillance-camera/api/live-stitched/snapshot?layout_id=porch")
        self.assertEqual(snapshot.status_code, 200)
        image = cv2.imdecode(np.frombuffer(snapshot.data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (360, 1280, 3))
        self.assertEqual(
            self.client.get("/surveillance-camera/api/live-stitched/snapshot?layout_id=nope").status_code, 404
        )

    def test_removing_a_camera_prunes_it_from_stitch_layouts(self):
        self._login_with_csrf()
        self.database.save_stitch_layouts([self._layout()])
        payload = self._configuration_payload()
        payload["cameras"][0]["id"] = "garage"
        payload["cameras"][0]["password"] = "secret"
        saved = self.client.put(
            "/surveillance-camera/api/configuration", json=payload, headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(saved.status_code, 200, saved.json)
        self.assertEqual(self.database.load_stitch_layouts(), [])

    def test_orientation_preview_applies_unsaved_rotation_to_raw_frame(self):
        import cv2
        import numpy as np

        raw = np.zeros((90, 160, 3), dtype=np.uint8)
        raw[:20, :40] = (0, 0, 255)  # red block in the top-left corner
        worker = self.app.extensions["surveillance_service"].workers["front"]
        url = "/surveillance-camera/api/cameras/front/orientation-preview"
        self.assertEqual(self.client.get(url).status_code, 401)
        with self.client.session_transaction() as session:
            session["authenticated"] = True

        self.assertEqual(self.client.get(url).status_code, 503)  # no raw frame yet
        worker.get_raw_frame = lambda: raw

        response = self.client.get(f"{url}?rotation=90&straighten=0")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        image = cv2.imdecode(np.frombuffer(response.data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (160, 90, 3))
        self.assertGreater(int(image[5, 85][2]), 200)  # block moved to the top-right

        straightened = self.client.get(f"{url}?rotation=0&straighten=5")
        image = cv2.imdecode(np.frombuffer(straightened.data, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(image.shape, (90, 160, 3))

        for query in ("rotation=45", "straighten=90", "rotation=abc"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(f"{url}?{query}").status_code, 400)
        self.assertEqual(
            self.client.get("/surveillance-camera/api/cameras/missing/orientation-preview").status_code, 404
        )

    def test_cleanup_api_reports_status_saves_settings_and_runs_manually(self):
        from types import SimpleNamespace

        from surveillance.cleanup import _CleanupLock

        self.assertEqual(self.client.get("/surveillance-camera/api/cleanup").status_code, 401)
        self._login_with_csrf()
        usage = SimpleNamespace(total=1000, used=500, free=500)
        with patch("surveillance.cleanup.shutil.disk_usage", return_value=usage):
            status = self.client.get("/surveillance-camera/api/cleanup")
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.headers["Cache-Control"], "no-store")
            self.assertEqual(status.json["settings"]["threshold_percent"], 90.0)
            self.assertEqual(status.json["disk"]["used_percent"], 50.0)
            self.assertIsNone(status.json["last_run"])
            self.assertFalse(status.json["running"])

            settings = {"enabled": False, "threshold_percent": 85, "target_percent": 60, "max_age_days": 14}
            self.assertEqual(
                self.client.put("/surveillance-camera/api/cleanup/settings", json=settings).status_code, 403
            )
            saved = self.client.put(
                "/surveillance-camera/api/cleanup/settings", json=settings,
                headers={"X-CSRF-Token": "test-csrf"},
            )
            self.assertEqual(saved.status_code, 200, saved.json)
            self.assertEqual(self.database.load_cleanup_settings()["max_age_days"], 14)
            # Cleanup settings must not leak into the runtime settings used at startup.
            self.assertNotIn("disk_cleanup", self.database.load_configuration()["settings"])
            rejected = self.client.put(
                "/surveillance-camera/api/cleanup/settings",
                json={**settings, "target_percent": 84}, headers={"X-CSRF-Token": "test-csrf"},
            )
            self.assertEqual(rejected.status_code, 400)

            with _CleanupLock(self.storage):
                busy = self.client.post(
                    "/surveillance-camera/api/cleanup/run", headers={"X-CSRF-Token": "test-csrf"}
                )
                self.assertEqual(busy.status_code, 409)

            started = self.client.post(
                "/surveillance-camera/api/cleanup/run", headers={"X-CSRF-Token": "test-csrf"}
            )
            self.assertEqual(started.status_code, 202)
            self.app.extensions["cleanup_thread"].join(timeout=10)
            status = self.client.get("/surveillance-camera/api/cleanup").json
        self.assertEqual(status["last_run"]["trigger"], "manual")
        self.assertEqual(status["last_run"]["status"], "completed")
        self.assertEqual(status["last_run"]["used_bytes_before"], 500)
        self.assertEqual(len(status["runs"]), 1)

    def test_playback_timeline_returns_recordings_and_snapshots(self):
        from surveillance.snapshots import snapshot_path

        base = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        event_id = self.database.add_event({
            "camera_id": "front", "camera_name": "Front Door",
            "detected_at": "2026-11-29T10:00:05Z", "clip_start": "2026-11-29T10:00:02Z",
            "clip_end": "2026-11-29T10:00:20+00:00", "duration": 18.0,
            "video_path": "front/clip.mp4", "thumbnail_path": "front/clip.jpg",
            "persons": 1, "vehicles": 0, "animals": 0, "classes": {},
        })
        self.database.add_event({
            "camera_id": "front", "camera_name": "Front Door",
            "detected_at": "2026-11-29T15:00:05Z", "clip_start": "2026-11-29T15:00:02Z",
            "clip_end": "2026-11-29T15:00:20+00:00", "duration": 18.0,
            "video_path": "front/later.mp4", "thumbnail_path": "front/later.jpg",
            "persons": 0, "vehicles": 1, "animals": 0, "classes": {},
        })
        for offset in (0, 15, 30):
            path = snapshot_path(self.storage, "front", base.timestamp() + offset)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\xff\xd8snapshot")

        start, end = base.timestamp() - 60, base.timestamp() + 3600
        url = f"/surveillance-camera/api/timeline?camera_id=front&start={start}&end={end}"
        self.assertEqual(self.client.get(url).status_code, 401)
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        self.assertEqual(self.client.get("/surveillance-camera/playback").status_code, 200)

        data = self.client.get(url).json
        self.assertEqual([item["id"] for item in data["recordings"]], [event_id])  # later clip is outside
        recording = data["recordings"][0]
        self.assertEqual(recording["start"], base.timestamp() + 2)
        self.assertEqual(recording["end"], base.timestamp() + 20)
        self.assertEqual(recording["video_url"], f"/surveillance-camera/media/{event_id}/video")
        self.assertEqual(data["snapshots"], [int(base.timestamp()) + offset for offset in (0, 15, 30)])
        self.assertEqual(data["snapshot_interval"], 15)

        image = self.client.get(f"/surveillance-camera/api/timeline/snapshot/front/{int(base.timestamp()) + 15}.jpg")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.mimetype, "image/jpeg")
        self.assertIn("max-age", image.headers["Cache-Control"])
        image.close()
        self.assertEqual(
            self.client.get(f"/surveillance-camera/api/timeline/snapshot/front/{int(base.timestamp()) + 5}.jpg").status_code,
            404,
        )
        for bad in (
            "camera_id=ghost&start=0&end=10",
            "camera_id=..%2F..&start=0&end=10",
            "camera_id=front&start=10&end=5",
            f"camera_id=front&start=0&end={49 * 3600}",
            "camera_id=front&start=abc&end=5",
        ):
            with self.subTest(query=bad):
                self.assertIn(self.client.get(f"/surveillance-camera/api/timeline?{bad}").status_code, (400, 404))

    def test_snapshot_settings_api(self):
        self._login_with_csrf()
        service = self.app.extensions["surveillance_service"]
        service.reload_snapshot_settings = Mock()
        data = self.client.get("/surveillance-camera/api/snapshots").json
        self.assertEqual(data["settings"]["interval_seconds"], 15)
        self.assertEqual(data["storage"]["files"], 0)
        settings = {"enabled": True, "interval_seconds": 30, "width": 960, "quality": 65, "retention_days": 14}
        self.assertEqual(self.client.put("/surveillance-camera/api/snapshots", json=settings).status_code, 403)
        saved = self.client.put("/surveillance-camera/api/snapshots", json=settings, headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(saved.status_code, 200, saved.json)
        service.reload_snapshot_settings.assert_called_once()
        self.assertEqual(self.database.load_snapshot_settings()["retention_days"], 14)
        self.assertNotIn("timeline_snapshots", self.database.load_configuration()["settings"])
        rejected = self.client.put(
            "/surveillance-camera/api/snapshots", json={**settings, "width": 1000},
            headers={"X-CSRF-Token": "test-csrf"},
        )
        self.assertEqual(rejected.status_code, 400)

    def test_login_does_not_redirect_to_external_or_backslash_urls(self):
        response = self.client.post(
            "/surveillance-camera/login?next=https://example.com",
            data={"username": "admin", "password": "pässword"},
        )
        self.assertEqual(response.headers["Location"], "/surveillance-camera/")

        self.client.post("/surveillance-camera/logout")
        response = self.client.post(
            "/surveillance-camera/login?next=%2Fsurveillance-camera%2F%5Cexample.com",
            data={"username": "admin", "password": "pässword"},
        )
        self.assertEqual(response.headers["Location"], "/surveillance-camera/")

    def test_root_returns_forbidden_and_application_is_mounted_under_prefix(self):
        self.assertEqual(self.client.get("/").status_code, 403)
        response = self.client.get("/surveillance-camera/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/surveillance-camera/login?next=/surveillance-camera/?")

    def test_http_requests_are_logged_with_status_and_duration(self):
        with self.assertLogs("surveillance.web", level="INFO") as captured:
            response = self.client.get("/")

        self.assertEqual(response.status_code, 403)
        self.assertTrue(
            any(
                "http_request method=GET path=/ status=403 duration_ms=" in message
                for message in captured.output
            ),
            captured.output,
        )

    def test_login_and_static_assets_use_application_prefix(self):
        login = self.client.get("/surveillance-camera/login")
        self.assertEqual(login.status_code, 200)
        self.assertIn(b"/surveillance-camera/static/style.css", login.data)

        with self.client.session_transaction() as session:
            session["authenticated"] = True
        dashboard = self.client.get("/surveillance-camera/")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'data-app-base="/surveillance-camera"', dashboard.data)
        self.assertIn(b"/surveillance-camera/static/app.js", dashboard.data)
        self.assertIn(b'id="memory-usage"', dashboard.data)
        self.assertIn(b"Configuration", dashboard.data)

    def test_dashboard_contains_recording_category_filters_and_reset(self):
        with self.client.session_transaction() as session:
            session["authenticated"] = True
        response = self.client.get("/surveillance-camera/")

        self.assertIn(b'data-filter="persons"', response.data)
        self.assertIn(b'data-filter="vehicles"', response.data)
        self.assertIn(b'data-filter="animals"', response.data)
        self.assertIn(b"All videos", response.data)
        self.assertIn(b'id="live-toggle"', response.data)
        self.assertIn(b'id="load-more"', response.data)
        self.assertIn(b'id="timeline-from"', response.data)
        self.assertIn(b'id="timeline-to"', response.data)
        self.assertIn(b'id="timeline-reset"', response.data)
        self.assertIn(b'id="timeline-histogram"', response.data)
        self.assertIn(b'id="timeline-recording-drilldown"', response.data)

        analytics = self.client.get("/surveillance-camera/analytics")
        self.assertEqual(analytics.status_code, 200)
        self.assertIn(b'id="hourly-chart" class="bar-chart hourly-chart" role="group"', analytics.data)
        self.assertIn(b'id="day-timeline"', analytics.data)
        self.assertIn(b'id="analytics-recording-drilldown"', analytics.data)

        configuration = self.client.get("/surveillance-camera/configuration")
        self.assertEqual(configuration.status_code, 200)
        self.assertIn(b'id="configuration-form"', configuration.data)
        self.assertIn(b"Save &amp; restart application", configuration.data)


if __name__ == "__main__":
    unittest.main()
