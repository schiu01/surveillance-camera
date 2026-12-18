import base64
import json
import logging
import smtplib
import ssl
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

import cv2
import numpy as np

from surveillance.database import DEFAULT_NOTIFICATION_SCHEDULE, EventDatabase
from surveillance.detection import Detection

LOGGER = logging.getLogger(__name__)
MIN_DIRECTION_DELTA = 0.02
MAX_TRACK_DISTANCE = 0.2
MAX_WHATSAPP_THUMBNAIL_BYTES = 48 * 1024
WHATSAPP_BRIDGE_URL = "http://127.0.0.1:8765"


def _notification_time_is_allowed(
    schedule: dict[str, Any], local_time: datetime | None = None
) -> bool:
    current_time = local_time or datetime.now().astimezone()
    allowed_hours = schedule.get("hours_by_weekday", {}).get(
        str(current_time.weekday()), []
    )
    return current_time.hour in allowed_hours


@dataclass(frozen=True)
class DirectionMatch:
    category: str
    direction: str
    label: str
    confidence: float


@dataclass(frozen=True)
class ObjectMovement:
    detection: Detection
    delta_x: float
    delta_y: float


def _detection_intersects_zone(
    detection: Detection,
    frame_width: int,
    frame_height: int,
    hot_zone: tuple[float, float, float, float],
) -> bool:
    zone_x1, zone_y1, zone_x2, zone_y2 = hot_zone
    x1, y1, x2, y2 = detection.box
    return (
        x1 / frame_width < zone_x2
        and x2 / frame_width > zone_x1
        and y1 / frame_height < zone_y2
        and y2 / frame_height > zone_y1
    )


def _hot_zone_matches(
    detections: list[Detection],
    frame_width: int,
    frame_height: int,
    hot_zone: tuple[float, float, float, float],
) -> list[DirectionMatch]:
    matches = []
    for detection in detections:
        if detection.category not in {"person", "vehicle"}:
            continue
        if _detection_intersects_zone(
            detection, frame_width, frame_height, hot_zone
        ):
            matches.append(DirectionMatch(
                detection.category,
                "hot_zone",
                detection.label,
                detection.confidence,
            ))
    return matches


def _lower_right_matches(
    movements: list[ObjectMovement],
) -> list[DirectionMatch]:
    matches = []
    for movement in movements:
        detection = movement.detection
        moved_down = movement.delta_y >= MIN_DIRECTION_DELTA
        if movement.delta_x >= MIN_DIRECTION_DELTA and moved_down:
            matches.append(DirectionMatch(
                detection.category,
                "lower_right",
                detection.label,
                detection.confidence,
            ))
    return matches


def _detection_message(camera_name: str, match: DirectionMatch) -> str:
    direction_label = (
        "intersecting the configured hot zone"
        if match.direction == "hot_zone"
        else "moving towards the lower-right of the image"
    )
    if match.category == "person":
        detected_object = "A person was detected"
    else:
        detected_object = f"A {match.label.lower()} was detected"
    return (
        f"Watchtower alert: {detected_object} by {camera_name} while "
        f"{direction_label}. Detection confidence: {match.confidence:.0%}."
    )


def _encode_whatsapp_thumbnail(frame: np.ndarray) -> bytes:
    height, width = frame.shape[:2]
    scale = min(320 / width, 240 / height, 1.0)
    thumbnail = cv2.resize(
        frame,
        (max(1, round(width * scale)), max(1, round(height * scale))),
        interpolation=cv2.INTER_AREA,
    )
    for quality in (45, 35, 25, 20):
        encoded, jpeg = cv2.imencode(
            ".jpg", thumbnail, [cv2.IMWRITE_JPEG_QUALITY, quality]
        )
        if not encoded:
            raise RuntimeError("Unable to encode WhatsApp notification thumbnail.")
        image = jpeg.tobytes()
        if len(image) <= MAX_WHATSAPP_THUMBNAIL_BYTES:
            return image
        thumbnail = cv2.resize(
            thumbnail,
            (max(1, round(thumbnail.shape[1] * 0.75)),
             max(1, round(thumbnail.shape[0] * 0.75))),
            interpolation=cv2.INTER_AREA,
        )
    raise RuntimeError("WhatsApp notification thumbnail exceeds the size limit.")


def send_whatsapp_message(
    phone_number: str, message: str, thumbnail_jpeg: bytes | None = None
) -> bool:
    payload: dict[str, Any] = {
        "phone_number": phone_number,
        "message": message,
    }
    if thumbnail_jpeg is not None:
        payload["thumbnail_jpeg"] = base64.b64encode(thumbnail_jpeg).decode("ascii")
    encoded_payload = json.dumps(payload).encode("utf-8")
    request = Request(
        f"{WHATSAPP_BRIDGE_URL}/send",
        data=encoded_payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read())
        if not isinstance(result, dict) or result.get("sent") is not True:
            LOGGER.error("WhatsApp bridge rejected a notification.")
            return False
        if (
            thumbnail_jpeg is not None
            and result.get("thumbnail_attached") is not True
        ):
            LOGGER.error("WhatsApp bridge did not confirm the image attachment.")
            return False
        return True
    except (
        OSError,
        TimeoutError,
        URLError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ):
        LOGGER.exception("Unable to send WhatsApp notification.")
        return False


class DetectionMotionTracker:
    def __init__(self) -> None:
        self.previous: dict[str, list[tuple[str, float, float, float, float]]] = {}

    def observe_movements(
        self,
        detections: list[Detection],
        frame_width: int,
        frame_height: int,
    ) -> list[ObjectMovement]:
        if frame_width <= 0 or frame_height <= 0:
            raise ValueError("Frame dimensions must be positive.")
        current: dict[
            str, list[tuple[Detection, float, float, float, float]]
        ] = {}
        for detection in detections:
            if detection.category not in {"person", "vehicle", "animal"}:
                continue
            x1, y1, x2, y2 = detection.box
            center = (
                ((x1 + x2) / 2) / frame_width,
                ((y1 + y2) / 2) / frame_height,
            )
            size = (
                max(0, x2 - x1) / frame_width,
                max(0, y2 - y1) / frame_height,
            )
            current.setdefault(detection.category, []).append(
                (detection, center[0], center[1], size[0], size[1])
            )

        movements: list[ObjectMovement] = []
        next_previous: dict[str, list[tuple[str, float, float, float, float]]] = {}
        for category, objects in current.items():
            old_tracks = self.previous.get(category, [])
            unused_old = set(range(len(old_tracks)))
            tracks: list[tuple[str, float, float, float, float]] = []
            for detection, center_x, center_y, width, height in objects:
                tracks.append((detection.label, center_x, center_y, width, height))
                if not unused_old:
                    continue
                matching_tracks = [
                    index for index in unused_old
                    if old_tracks[index][0] == detection.label
                ]
                if not matching_tracks:
                    continue
                old_index = min(
                    matching_tracks,
                    key=lambda index: (
                        (old_tracks[index][1] - center_x) ** 2
                        + (old_tracks[index][2] - center_y) ** 2
                    ),
                )
                _, old_x, old_y, _, _ = old_tracks[old_index]
                unused_old.remove(old_index)
                delta_x = center_x - old_x
                delta_y = center_y - old_y
                distance = (delta_x ** 2 + delta_y ** 2) ** 0.5
                if distance > MAX_TRACK_DISTANCE:
                    continue
                minimum_distance = max(
                    0.015,
                    0.06 * (width * height) ** 0.5,
                )
                if distance >= minimum_distance:
                    movements.append(ObjectMovement(detection, delta_x, delta_y))
            next_previous[category] = tracks
        self.previous = next_previous
        return movements

    def observe(
        self,
        detections: list[Detection],
        frame_width: int,
        frame_height: int,
        towards_camera_y: float,
    ) -> list[DirectionMatch]:
        movements = self.observe_movements(detections, frame_width, frame_height)
        matches = _hot_zone_matches(
            [movement.detection for movement in movements],
            frame_width,
            frame_height,
            (0.0, towards_camera_y, 1.0, 1.0),
        )
        matches.extend(_lower_right_matches(movements))
        return matches


class EmailNotificationService:
    def __init__(self, database: EventDatabase) -> None:
        self.database = database
        self.reload_configuration()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="email-notifications")
        self.trackers: dict[str, DetectionMotionTracker] = {}
        self.cooldowns: dict[tuple[str, str, str, str], float] = {}
        self.cooldown_lock = threading.Lock()

    def reload_configuration(self) -> None:
        configuration = self.database.load_configuration()
        self.email_configuration = configuration.get("email_notifications", {})
        self.whatsapp_configuration = configuration.get("whatsapp_notifications", {})
        self.notification_schedule = configuration.get(
            "notification_schedule", DEFAULT_NOTIFICATION_SCHEDULE
        )
        self.camera_preferences = {
            preference["camera_id"]: preference
            for preference in configuration.get("camera_notification_preferences", [])
        }

    def observe_detections(
        self,
        camera_id: str,
        camera_name: str,
        detections: list[Detection],
        frame_width: int,
        frame_height: int,
        # The frame for a WhatsApp thumbnail, or a function that makes it (only called
        # when an alert is actually sent, since full-resolution frames are costly).
        frame: np.ndarray | Callable[[], np.ndarray] | None = None,
        detected_at: str | None = None,
    ) -> list[Detection]:
        preferences = self.camera_preferences.get(camera_id)
        tracker = self.trackers.setdefault(camera_id, DetectionMotionTracker())
        movements = tracker.observe_movements(
            detections,
            frame_width,
            frame_height,
        )
        moving_detections = [movement.detection for movement in movements]
        if preferences is None:
            return moving_detections
        hot_zone = (
            float(preferences.get("hot_zone_x1", 0.0)),
            float(preferences.get("hot_zone_y1", preferences.get("towards_camera_y", 0.7))),
            float(preferences.get("hot_zone_x2", 1.0)),
            float(preferences.get("hot_zone_y2", 1.0)),
        )
        matches = _hot_zone_matches(
            moving_detections,
            frame_width,
            frame_height,
            hot_zone,
        )
        lower_right_movements = [
            movement
            for movement in movements
            if movement.detection.category != "vehicle"
            or _detection_intersects_zone(
                movement.detection, frame_width, frame_height, hot_zone
            )
        ]
        matches.extend(_lower_right_matches(lower_right_movements))
        matches = [
            match for match in matches
            if match.category in {"person", "vehicle"}
        ]
        if not matches:
            return moving_detections
        if not (
            self.email_configuration.get("enabled")
            or self.whatsapp_configuration.get("enabled")
        ):
            return moving_detections
        if not _notification_time_is_allowed(self.notification_schedule):
            return moving_detections
        now = time.monotonic()
        occurred_at = detected_at or datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        whatsapp_thumbnail: bytes | None = None
        thumbnail_attempted = False
        queued_categories: set[tuple[str, str]] = set()
        for match in matches:
            if not preferences.get(f"notify_{'person' if match.category == 'person' else 'vehicle'}"):
                continue
            if not preferences.get(
                "notify_towards_camera" if match.direction == "hot_zone"
                else "notify_lower_right"
            ):
                continue
            channels = (
                ("email", self.email_configuration.get("enabled")),
                ("whatsapp", self.whatsapp_configuration.get("enabled")),
            )
            for channel, enabled in channels:
                if not enabled:
                    continue
                queued_category = (channel, match.category)
                if queued_category in queued_categories:
                    continue
                if channel == "whatsapp" and not thumbnail_attempted:
                    thumbnail_attempted = True
                    if frame is None:
                        LOGGER.error(
                            "Cannot send WhatsApp detection alert without a camera frame "
                            "for its thumbnail camera=%s",
                            camera_id,
                        )
                    else:
                        try:
                            whatsapp_thumbnail = _encode_whatsapp_thumbnail(
                                frame() if callable(frame) else frame
                            )
                        except (cv2.error, RuntimeError, ValueError):
                            LOGGER.exception(
                                "Unable to create WhatsApp thumbnail for camera %s.",
                                camera_name,
                            )
                if channel == "whatsapp" and whatsapp_thumbnail is None:
                    continue
                cooldown_key = (channel, camera_id, match.category, "notification")
                channel_config = (
                    self.whatsapp_configuration
                    if channel == "whatsapp"
                    else self.email_configuration
                )
                channel_cooldown = int(channel_config.get("cooldown_minutes", 60)) * 60
                with self.cooldown_lock:
                    # No default of 0.0: monotonic time starts near zero at boot, so
                    # that would suppress every alert for the first cooldown period.
                    last_sent = self.cooldowns.get(cooldown_key)
                    if last_sent is not None and now - last_sent < channel_cooldown:
                        continue
                    self.cooldowns[cooldown_key] = now
                if channel == "whatsapp":
                    future = self.executor.submit(
                        self._send_whatsapp,
                        dict(channel_config),
                        camera_name,
                        match,
                        whatsapp_thumbnail,
                    )
                else:
                    future = self.executor.submit(
                        self._send_email, dict(channel_config), camera_name, match
                    )
                queued_categories.add(queued_category)
                future.add_done_callback(
                    lambda completed, key=cooldown_key, reserved=now,
                    selected_channel=channel, selected_match=match,
                    event_time=occurred_at:
                        self._notification_completed(
                            completed,
                            key,
                            reserved,
                            camera_id,
                            event_time,
                            selected_channel,
                            selected_match,
                        )
                )
        return moving_detections

    def _notification_completed(
        self,
        future: Future[bool],
        key: tuple[str, str, str, str],
        reserved: float,
        camera_id: str,
        detected_at: str,
        channel: str,
        match: DirectionMatch,
    ) -> None:
        if not self._release_failed_cooldown(future, key, reserved):
            return
        try:
            self.database.add_notification_delivery(
                camera_id,
                detected_at,
                channel,
                match.category,
                match.direction,
            )
        except Exception:
            LOGGER.exception(
                "Notification was sent but its delivery record could not be saved "
                "camera=%s channel=%s category=%s",
                camera_id,
                channel,
                match.category,
            )
            return
        LOGGER.info(
            "Detection notification sent camera=%s channel=%s category=%s direction=%s",
            camera_id,
            channel,
            match.category,
            match.direction,
        )

    def _release_failed_cooldown(
        self, future: Future[bool], key: tuple[str, str, str, str], reserved: float
    ) -> bool:
        try:
            succeeded = future.result()
        except Exception:
            LOGGER.exception("Unexpected error while sending a detection notification.")
            succeeded = False
        if not succeeded:
            with self.cooldown_lock:
                if self.cooldowns.get(key) == reserved:
                    self.cooldowns.pop(key, None)
        return succeeded

    def _send_whatsapp(
        self,
        configuration: dict[str, Any],
        camera_name: str,
        match: DirectionMatch,
        thumbnail_jpeg: bytes | None = None,
    ) -> bool:
        return send_whatsapp_message(
            configuration["phone_number"],
            _detection_message(camera_name, match),
            thumbnail_jpeg,
        )

    def _send_email(
        self,
        configuration: dict[str, Any],
        camera_name: str,
        match: DirectionMatch,
    ) -> bool:
        message = EmailMessage()
        message["Subject"] = f"Watchtower alert: {match.category} at {camera_name}"
        message["From"] = configuration["from_email"]
        message["To"] = configuration["to_email"]
        message.set_content(_detection_message(camera_name, match))

        host = configuration["smtp_host"]
        port = int(configuration["smtp_port"])
        security = configuration["security"]
        context = ssl.create_default_context()
        try:
            if security == "ssl":
                with smtplib.SMTP_SSL(
                    host, port, timeout=15, context=context
                ) as client:
                    self._authenticate_and_send(client, configuration, message)
            else:
                with smtplib.SMTP(host, port, timeout=15) as client:
                    client.ehlo()
                    if security == "starttls":
                        client.starttls(context=context)
                        client.ehlo()
                    self._authenticate_and_send(client, configuration, message)
            return True
        except (OSError, smtplib.SMTPException):
            LOGGER.exception(
                "Unable to send detection notification camera=%s category=%s direction=%s",
                camera_name,
                match.category,
                match.direction,
            )
            return False

    @staticmethod
    def _authenticate_and_send(
        client: smtplib.SMTP,
        configuration: dict[str, Any],
        message: EmailMessage,
    ) -> None:
        if configuration.get("username"):
            client.login(configuration["username"], configuration["password"])
        client.send_message(message)

    def close(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)


def get_whatsapp_bridge_status() -> dict[str, Any]:
    request = Request(f"{WHATSAPP_BRIDGE_URL}/status", method="GET")
    try:
        with urlopen(request, timeout=3) as response:
            status = json.loads(response.read())
    except (
        OSError,
        TimeoutError,
        URLError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as error:
        raise RuntimeError("The WhatsApp Web bridge is not responding.") from error
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("ready"), bool)
        or not isinstance(status.get("state"), str)
        or (
            status.get("qr_data_url") is not None
            and not isinstance(status["qr_data_url"], str)
        )
    ):
        raise RuntimeError("The WhatsApp Web bridge returned an invalid status.")
    return status
