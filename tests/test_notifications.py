import base64
import json
import threading
import unittest
from datetime import datetime

import numpy as np
from unittest.mock import Mock, patch

from surveillance.detection import Detection
from surveillance.notifications import (
    DetectionMotionTracker,
    DirectionMatch,
    EmailNotificationService,
    _notification_time_is_allowed,
    get_whatsapp_bridge_status,
    send_whatsapp_message,
)


def person_at(center_x: float, center_y: float) -> Detection:
    return Detection(
        "person",
        "person",
        0.9,
        (
            int((center_x - 0.02) * 1000),
            int((center_y - 0.02) * 1000),
            int((center_x + 0.02) * 1000),
            int((center_y + 0.02) * 1000),
        ),
    )


def vehicle_at(center_x: float, center_y: float) -> Detection:
    return Detection(
        "car",
        "vehicle",
        0.9,
        (
            int((center_x - 0.08) * 1000),
            int((center_y - 0.06) * 1000),
            int((center_x + 0.08) * 1000),
            int((center_y + 0.06) * 1000),
        ),
    )


class DetectionMotionTrackerTests(unittest.TestCase):
    def test_detects_hot_zone_overlap_and_lower_right_motion(self):
        tracker = DetectionMotionTracker()
        tracker.observe([person_at(0.5, 0.65)], 1000, 1000, 0.7)

        matches = tracker.observe([person_at(0.54, 0.74)], 1000, 1000, 0.7)

        self.assertEqual(
            {(match.category, match.direction) for match in matches},
            {("person", "hot_zone"), ("person", "lower_right")},
        )

    def test_tracks_animals_for_recording_and_rejects_bad_dimensions(self):
        tracker = DetectionMotionTracker()
        first = Detection("raccoon", "animal", 0.9, (400, 400, 600, 600))
        moved = Detection("raccoon", "animal", 0.9, (440, 470, 640, 670))
        self.assertEqual(tracker.observe_movements([first], 1000, 1000), [])
        self.assertEqual(
            [movement.detection for movement in
             tracker.observe_movements([moved], 1000, 1000)],
            [moved],
        )
        with self.assertRaises(ValueError):
            tracker.observe([], 0, 1000, 0.7)

    def test_stationary_vehicle_is_not_movement_when_other_object_moves(self):
        tracker = DetectionMotionTracker()
        parked_vehicle = vehicle_at(0.7, 0.6)
        tracker.observe_movements(
            [parked_vehicle, person_at(0.1, 0.1)], 1000, 1000
        )

        movements = tracker.observe_movements(
            [parked_vehicle, person_at(0.16, 0.18)], 1000, 1000
        )

        self.assertEqual(
            [(movement.detection.category, movement.detection.label) for movement in movements],
            [("person", "person")],
        )

    def test_box_expansion_without_centroid_motion_is_not_movement(self):
        tracker = DetectionMotionTracker()
        tracker.observe_movements([vehicle_at(0.5, 0.5)], 1000, 1000)
        larger_vehicle = Detection("car", "vehicle", 0.9, (400, 425, 600, 575))

        movements = tracker.observe_movements([larger_vehicle], 1000, 1000)

        self.assertEqual(movements, [])

    def test_box_centroid_motion_is_movement(self):
        tracker = DetectionMotionTracker()
        tracker.observe_movements([vehicle_at(0.5, 0.5)], 1000, 1000)

        movements = tracker.observe_movements([vehicle_at(0.5, 0.54)], 1000, 1000)

        self.assertEqual([movement.detection for movement in movements], [vehicle_at(0.5, 0.54)])


class EmailNotificationServiceTests(unittest.TestCase):
    def setUp(self):
        self.configuration = {
            "email_notifications": {
                "enabled": True,
                "smtp_host": "mail.example.test",
                "smtp_port": 587,
                "security": "starttls",
                "username": "camera-alerts",
                "password": "smtp-secret",
                "from_email": "camera@example.test",
                "to_email": "owner@example.test",
                "cooldown_minutes": 60,
            },
            "whatsapp_notifications": {
                "enabled": False,
                "phone_number": "",
                "cooldown_minutes": 60,
            },
            "camera_notification_preferences": [{
                "camera_id": "front",
                "notify_person": True,
                "notify_vehicle": False,
                "notify_towards_camera": True,
                "notify_lower_right": False,
                "towards_camera_y": 0.7,
            }],
        }
        self.database = Mock()
        self.database.load_configuration.return_value = self.configuration
        self.service = EmailNotificationService(self.database)

    def tearDown(self):
        self.service.close()

    def test_sends_only_matching_camera_category_and_direction(self):
        self.service.camera_preferences["front"]["towards_camera_y"] = 0.75
        sent = threading.Event()
        self.service._send_email = Mock(
            side_effect=lambda *args: sent.set() or len(args) == 3
        )
        self.service.observe_detections("other", "Other", [person_at(0.5, 0.72)], 1000, 1000)
        self.service.observe_detections("front", "Front", [person_at(0.5, 0.72)], 1000, 1000)
        self.service.observe_detections("front", "Front", [person_at(0.5, 0.79)], 1000, 1000)

        self.assertTrue(sent.wait(1))
        self.service._send_email.assert_called_once()
        self.assertEqual(self.service._send_email.call_args.args[2].direction, "hot_zone")

    def test_box_overlap_without_centroid_movement_does_not_notify(self):
        self.service.camera_preferences["front"].update(
            notify_person=True,
            notify_vehicle=True,
            notify_towards_camera=True,
        )
        self.service._send_email = Mock(return_value=True)
        self.service.camera_preferences["front"].update(hot_zone_y1=0.7)
        stationary = Detection("person", "person", 0.9, (480, 680, 520, 760))
        larger_stationary = Detection("person", "person", 0.9, (460, 660, 540, 780))

        self.service.observe_detections("front", "Front", [stationary], 1000, 1000)
        self.service.observe_detections("front", "Front", [stationary], 1000, 1000)
        self.service.observe_detections("front", "Front", [larger_stationary], 1000, 1000)

        self.service._send_email.assert_not_called()

    def test_moving_vehicle_into_hot_zone_notifies(self):
        self.service.camera_preferences["front"].update(
            notify_person=False,
            notify_vehicle=True,
            notify_towards_camera=True,
            hot_zone_x1=0.4,
            hot_zone_y1=0.7,
            hot_zone_x2=0.6,
            hot_zone_y2=0.9,
        )
        self.service._send_email = Mock(return_value=True)
        outside = vehicle_at(0.5, 0.64)
        inside = vehicle_at(0.5, 0.72)

        self.service.observe_detections("front", "Front", [outside], 1000, 1000)
        self.service.observe_detections("front", "Front", [inside], 1000, 1000)

        self.service._send_email.assert_called_once()
        self.assertEqual(self.service._send_email.call_args.args[2].direction, "hot_zone")

    def test_moving_vehicle_outside_hot_zone_does_not_notify_lower_right(self):
        self.service.camera_preferences["front"].update(
            notify_vehicle=True,
            notify_towards_camera=False,
            notify_lower_right=True,
            hot_zone_x1=0.4,
            hot_zone_y1=0.7,
            hot_zone_x2=0.6,
            hot_zone_y2=0.9,
        )
        self.service._send_email = Mock(return_value=True)

        self.service.observe_detections(
            "front", "Front", [vehicle_at(0.5, 0.3)], 1000, 1000
        )
        self.service.observe_detections(
            "front", "Front", [vehicle_at(0.55, 0.4)], 1000, 1000
        )

        self.service._send_email.assert_not_called()

    def test_moving_vehicle_inside_hot_zone_can_match_lower_right_rule(self):
        self.service.camera_preferences["front"].update(
            notify_vehicle=True,
            notify_towards_camera=False,
            notify_lower_right=True,
            hot_zone_x1=0.4,
            hot_zone_y1=0.7,
            hot_zone_x2=0.6,
            hot_zone_y2=0.9,
        )
        sent = threading.Event()
        self.service._send_email = Mock(
            side_effect=lambda *args: sent.set() or True
        )

        self.service.observe_detections(
            "front", "Front", [vehicle_at(0.42, 0.7)], 1000, 1000
        )
        self.service.observe_detections(
            "front", "Front", [vehicle_at(0.5, 0.78)], 1000, 1000
        )

        self.assertTrue(sent.wait(1))
        self.assertEqual(self.service._send_email.call_args.args[2].direction, "lower_right")

    def test_first_detection_inside_zone_notifies_people_and_vehicles(self):
        self.service.camera_preferences["front"].update(
            notify_person=True,
            notify_vehicle=True,
            notify_towards_camera=True,
            hot_zone_x1=0.4,
            hot_zone_y1=0.7,
            hot_zone_x2=0.6,
            hot_zone_y2=0.9,
        )
        sent = threading.Event()
        sent_count = []
        self.service.email_configuration["cooldown_minutes"] = 0
        self.service._send_email = Mock(
            side_effect=lambda *args: (
                sent_count.append(args),
                sent.set() if len(sent_count) == 2 else None,
                True,
            )[-1]
        )

        self.service.observe_detections(
            "front",
            "Front",
            [
                person_at(0.5, 0.8),
                vehicle_at(0.5, 0.8),
            ],
            1000,
            1000,
        )
        self.service.observe_detections(
            "front",
            "Front",
            [
                person_at(0.5, 0.84),
                vehicle_at(0.5, 0.84),
            ],
            1000,
            1000,
        )

        self.assertTrue(sent.wait(1))
        self.assertEqual(self.service._send_email.call_count, 2)
        self.assertEqual(
            {call.args[2].category for call in self.service._send_email.call_args_list},
            {"person", "vehicle"},
        )

    def test_sends_nothing_when_both_channels_are_disabled(self):
        self.service.email_configuration["enabled"] = False
        self.service._send_email = Mock(return_value=True)
        self.service._send_whatsapp = Mock(return_value=True)

        self.service.observe_detections("front", "Front", [person_at(0.5, 0.65)], 1000, 1000)
        self.service.observe_detections("front", "Front", [person_at(0.5, 0.74)], 1000, 1000)

        self.service._send_email.assert_not_called()
        self.service._send_whatsapp.assert_not_called()

    def test_stationary_vehicle_does_not_notify_when_other_pixels_move(self):
        self.service.camera_preferences["front"].update(
            notify_vehicle=True,
            notify_person=False,
            notify_towards_camera=True,
        )
        self.service._send_email = Mock(return_value=True)
        parked_vehicle = vehicle_at(0.5, 0.5)

        self.service.observe_detections(
            "front", "Front", [parked_vehicle], 1000, 1000
        )
        moving_detections = self.service.observe_detections(
            "front", "Front", [parked_vehicle], 1000, 1000
        )

        self.assertEqual(moving_detections, [])
        self.service._send_email.assert_not_called()

    def test_moving_animal_is_returned_for_recording_without_vehicle_alert(self):
        self.service.camera_preferences["front"]["notify_vehicle"] = True
        self.service._send_email = Mock(return_value=True)
        first = Detection("raccoon", "animal", 0.9, (400, 400, 600, 600))
        moved = Detection("raccoon", "animal", 0.9, (440, 470, 640, 670))

        self.service.observe_detections("front", "Front", [first], 1000, 1000)
        moving_detections = self.service.observe_detections(
            "front", "Front", [moved], 1000, 1000
        )

        self.assertEqual(moving_detections, [moved])
        self.service._send_email.assert_not_called()

    def test_schedule_allows_selected_monday_hours_only(self):
        schedule = {
            "timezone": "local",
            "hours_by_weekday": {
                str(day): ([1, 2, 20] if day == 0 else [])
                for day in range(7)
            },
        }

        self.assertTrue(_notification_time_is_allowed(schedule, datetime(2026, 10, 26, 1)))
        self.assertTrue(_notification_time_is_allowed(schedule, datetime(2026, 10, 26, 2)))
        self.assertTrue(_notification_time_is_allowed(schedule, datetime(2026, 10, 26, 20)))
        self.assertFalse(_notification_time_is_allowed(schedule, datetime(2026, 10, 26, 3)))
        self.assertFalse(_notification_time_is_allowed(schedule, datetime(2026, 10, 27, 1)))

    def test_detections_outside_schedule_do_not_send_notifications(self):
        self.service.notification_schedule = {
            "timezone": "local",
            "hours_by_weekday": {str(day): [] for day in range(7)},
        }
        self.service._send_email = Mock(return_value=True)
        self.service.observe_detections(
            "front", "Front", [person_at(0.5, 0.65)], 1000, 1000
        )
        self.service.observe_detections(
            "front", "Front", [person_at(0.5, 0.74)], 1000, 1000
        )

        self.service._send_email.assert_not_called()

    def test_first_notification_is_sent_soon_after_boot(self):
        # time.monotonic() starts near zero at boot; the first alert must not be
        # mistaken for one sent at monotonic time 0 and held back by the cooldown.
        sent = threading.Event()
        self.service._send_email = Mock(side_effect=lambda *args: sent.set() or True)

        with patch("surveillance.notifications.time.monotonic", return_value=5.0):
            self.service.observe_detections(
                "front", "Front", [person_at(0.5, 0.65)], 1000, 1000
            )
            self.service.observe_detections(
                "front", "Front", [person_at(0.5, 0.74)], 1000, 1000
            )

        self.assertTrue(sent.wait(1))
        self.service._send_email.assert_called_once()

    def test_sends_whatsapp_only_when_channel_is_enabled(self):
        self.service.email_configuration["enabled"] = False
        self.service.whatsapp_configuration.update(
            enabled=True, phone_number="+14155552671"
        )
        sent = threading.Event()
        self.service._send_whatsapp = Mock(
            side_effect=lambda *args: sent.set() or len(args) == 4
        )

        frame = np.zeros((480, 640, 3), dtype=np.uint8)
        self.service.observe_detections(
            "front", "Front", [person_at(0.5, 0.65)], 1000, 1000, frame
        )
        self.service.observe_detections(
            "front", "Front", [person_at(0.5, 0.74)], 1000, 1000, frame
        )

        self.assertTrue(sent.wait(1))
        self.service._send_whatsapp.assert_called_once()
        self.assertEqual(
            self.service._send_whatsapp.call_args.args[2].direction, "hot_zone"
        )
        thumbnail = self.service._send_whatsapp.call_args.args[3]
        self.assertTrue(thumbnail.startswith(b"\xff\xd8\xff"))
        self.assertLessEqual(len(thumbnail), 48 * 1024)

    def test_hot_zone_and_lower_right_match_send_one_whatsapp_message(self):
        self.service.email_configuration["enabled"] = False
        self.service.whatsapp_configuration.update(
            enabled=True,
            phone_number="+14155552671",
            cooldown_minutes=0,
        )
        self.service.camera_preferences["front"]["notify_lower_right"] = True
        sent = threading.Event()
        self.service._send_whatsapp = Mock(
            side_effect=lambda *args: sent.set() or len(args) == 4
        )
        frame = np.zeros((480, 640, 3), dtype=np.uint8)

        self.service.observe_detections(
            "front", "Front", [person_at(0.5, 0.65)], 1000, 1000, frame
        )
        self.service.observe_detections(
            "front", "Front", [person_at(0.54, 0.74)], 1000, 1000, frame
        )

        self.assertTrue(sent.wait(1))
        self.service._send_whatsapp.assert_called_once()
        thumbnail = self.service._send_whatsapp.call_args.args[3]
        self.assertTrue(thumbnail.startswith(b"\xff\xd8\xff"))

    def test_whatsapp_alert_is_not_sent_without_an_encoded_thumbnail(self):
        self.service.email_configuration["enabled"] = False
        self.service.whatsapp_configuration["enabled"] = True
        self.service._send_whatsapp = Mock(return_value=True)
        frame = np.zeros((480, 640, 3), dtype=np.uint8)

        with patch(
            "surveillance.notifications._encode_whatsapp_thumbnail",
            side_effect=RuntimeError("test encoding failure"),
        ):
            self.service.observe_detections(
                "front", "Front", [person_at(0.5, 0.65)], 1000, 1000, frame
            )
            self.service.observe_detections(
                "front", "Front", [person_at(0.5, 0.74)], 1000, 1000, frame
            )

        self.service._send_whatsapp.assert_not_called()
        self.assertEqual(self.service.cooldowns, {})

    def test_successful_delivery_is_recorded_with_detection_time(self):
        self.service.email_configuration["enabled"] = False
        self.service.whatsapp_configuration.update(
            enabled=True, phone_number="+14155552671"
        )
        stored = threading.Event()
        self.database.add_notification_delivery.side_effect = (
            lambda *args: stored.set()
        )
        self.service._send_whatsapp = Mock(return_value=True)
        detected_at = "2026-10-30T12:00:01Z"
        frame = np.zeros((480, 640, 3), dtype=np.uint8)

        self.service.observe_detections(
            "front",
            "Front",
            [person_at(0.5, 0.65)],
            1000,
            1000,
            frame,
            detected_at=detected_at,
        )
        self.service.observe_detections(
            "front",
            "Front",
            [person_at(0.5, 0.74)],
            1000,
            1000,
            frame,
            detected_at=detected_at,
        )

        self.assertTrue(stored.wait(1))
        self.database.add_notification_delivery.assert_called_once_with(
            "front",
            detected_at,
            "whatsapp",
            "person",
            "hot_zone",
        )

    def test_whatsapp_http_request_contains_alert_and_thumbnail(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"sent":true,"thumbnail_attached":true}'
        match = DirectionMatch("person", "hot_zone", "person", 0.9)
        thumbnail = b"\xff\xd8\xffsmall-jpeg"
        with patch("surveillance.notifications.urlopen", return_value=response) as urlopen:
            succeeded = self.service._send_whatsapp(
                {"phone_number": "+14155552671"}, "Front", match, thumbnail
            )

        self.assertTrue(succeeded)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8765/send")
        payload = json.loads(request.data)
        self.assertEqual(payload["phone_number"], "+14155552671")
        self.assertIn("A person was detected", payload["message"])
        self.assertIn("Watchtower alert", payload["message"])
        self.assertEqual(
            base64.b64decode(payload["thumbnail_jpeg"]), thumbnail
        )

    def test_whatsapp_delivery_requires_bridge_to_confirm_thumbnail(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"sent":true,"thumbnail_attached":false}'

        with patch("surveillance.notifications.urlopen", return_value=response):
            sent = send_whatsapp_message(
                "+14155552671",
                "Test alert",
                b"\xff\xd8\xffthumbnail",
            )

        self.assertFalse(sent)

    def test_reads_bridge_connection_and_pairing_state(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = (
            b'{"ready":false,"state":"qr","qr_data_url":"data:image/png;base64,abc"}'
        )
        with patch("surveillance.notifications.urlopen", return_value=response):
            status = get_whatsapp_bridge_status()

        self.assertEqual(status["state"], "qr")
        self.assertTrue(status["qr_data_url"].startswith("data:image/png;base64,"))

    def test_reload_configuration_applies_whatsapp_opt_out(self):
        self.service.whatsapp_configuration["enabled"] = True
        self.configuration["whatsapp_notifications"]["enabled"] = False

        self.service.reload_configuration()

        self.assertFalse(self.service.whatsapp_configuration["enabled"])

    def test_reload_configuration_applies_notification_schedule(self):
        schedule = {
            "timezone": "local",
            "hours_by_weekday": {
                str(day): ([1, 2, 20] if day == 0 else [])
                for day in range(7)
            },
        }
        self.configuration["notification_schedule"] = schedule

        self.service.reload_configuration()

        self.assertEqual(self.service.notification_schedule, schedule)

    def test_smtp_uses_starttls_and_authenticates(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        match = DirectionMatch("person", "hot_zone", "person", 0.9)
        with patch("surveillance.notifications.smtplib.SMTP", return_value=client):
            succeeded = self.service._send_email(
                self.configuration["email_notifications"], "Front", match
            )

        self.assertTrue(succeeded)
        client.starttls.assert_called_once()
        client.login.assert_called_once_with("camera-alerts", "smtp-secret")
        client.send_message.assert_called_once()
        self.assertIn(
            "A person was detected",
            client.send_message.call_args.args[0].get_content(),
        )

    def test_failed_email_does_not_consume_cooldown(self):
        failed_future = Mock()
        failed_future.result.return_value = False
        key = ("email", "front", "person", "notification")
        self.service.cooldowns[key] = 123.0
        self.service._release_failed_cooldown(failed_future, key, 123.0)
        self.assertNotIn(key, self.service.cooldowns)


if __name__ == "__main__":
    unittest.main()
