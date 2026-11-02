import hmac
import logging
import math
import re
import secrets
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Blueprint, abort, current_app, g, jsonify, redirect, render_template, request,
    send_file, session, stream_with_context, url_for,
)
from surveillance.notifications import (
    get_whatsapp_bridge_status,
    send_whatsapp_message,
)
from surveillance.time_utils import server_timezone_name

LOGGER = logging.getLogger(__name__)
APP_PREFIX = "/surveillance-camera"
web = Blueprint("web", __name__, url_prefix=APP_PREFIX)


@web.app_context_processor
def inject_server_timezone():
    return {"server_timezone": server_timezone_name()}


def _settings():
    return current_app.extensions["surveillance_settings"]


def _database():
    return current_app.extensions["surveillance_database"]


def _service():
    return current_app.extensions["surveillance_service"]


def _signal_live_streams() -> None:
    lock = current_app.extensions.setdefault("live_streams_lock", threading.Lock())
    streams = current_app.extensions.setdefault("live_streams", set())
    with lock:
        for stop_event in tuple(streams):
            stop_event.set()


def _event_date(required: bool = True) -> str | None:
    date = request.args.get("date", "")
    if not date and not required:
        return None
    try:
        parsed_date = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        abort(400, description="date must use YYYY-MM-DD format")
    if parsed_date.strftime("%Y-%m-%d") != date:
        abort(400, description="date must use YYYY-MM-DD format")
    return date


def _event_time_bounds(
    date: str | None,
    max_hours: int = 50,
) -> tuple[str, str] | None:
    start_value = request.args.get("from_time")
    end_value = request.args.get("to_time")
    if start_value is None and end_value is None:
        return None
    try:
        start = datetime.fromisoformat(start_value or "")
        end = datetime.fromisoformat(end_value or "")
    except ValueError:
        abort(400, description="from_time and to_time must be ISO datetimes")
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        abort(400, description="time bounds must be timezone-aware and non-empty")
    duration = end - start
    if duration > timedelta(hours=max_hours):
        abort(400, description=f"time windows cannot exceed {max_hours} hours")
    if date is None:
        now = datetime.now(timezone.utc)
        if start < now - timedelta(hours=48, minutes=1):
            abort(400, description="rolling time windows cannot start more than 48 hours ago")
        if end > now + timedelta(hours=2, minutes=1):
            abort(400, description="rolling time windows cannot extend more than 2 hours ahead")
    return start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")


def _event_categories() -> tuple[str, ...]:
    categories = tuple(dict.fromkeys(request.args.getlist("category")))
    if not set(categories).issubset({"persons", "vehicles", "animals"}):
        abort(400, description="category must be persons, vehicles, or animals")
    return categories


def _event_time_range() -> tuple[int, int] | None:
    start_value = request.args.get("from_minute")
    end_value = request.args.get("to_minute")
    if start_value is None and end_value is None:
        return None
    try:
        start = int(start_value or "")
        end = int(end_value or "")
    except ValueError:
        abort(400, description="from_minute and to_minute must be integers")
    if not 0 <= start < end <= 1440:
        abort(400, description="time range must be within the day and non-empty")
    return start, end


@web.before_app_request
def require_login():
    g.request_started_at = time.perf_counter()
    if request.endpoint in {"web.login", "static"}:
        return None
    if request.path == "/":
        abort(403)
    if not session.get("authenticated"):
        if request.path.startswith(f"{APP_PREFIX}/api/") or request.path.startswith(f"{APP_PREFIX}/live/") or request.path.startswith(f"{APP_PREFIX}/media/"):
            return jsonify({"error": "Authentication required."}), 401
        return redirect(url_for("web.login", next=request.full_path))
    return None


@web.after_app_request
def log_request(response):
    started_at = getattr(g, "request_started_at", time.perf_counter())
    duration_ms = (time.perf_counter() - started_at) * 1000
    LOGGER.info(
        "http_request method=%s path=%s status=%s duration_ms=%.1f",
        request.method,
        request.path,
        response.status_code,
        duration_ms,
    )
    return response


@web.route("/login", methods=["GET", "POST"])
def login():
    settings = _settings()
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if hmac.compare_digest(username.encode("utf-8"), settings.app_username.encode("utf-8")) and hmac.compare_digest(password.encode("utf-8"), settings.app_password.encode("utf-8")):
            session.clear()
            session["authenticated"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            destination = request.args.get("next", "")
            parsed_destination = urlsplit(destination)
            if (
                parsed_destination.path.startswith("/")
                and (
                    parsed_destination.path == APP_PREFIX
                    or parsed_destination.path.startswith(f"{APP_PREFIX}/")
                )
                and not parsed_destination.netloc
                and not parsed_destination.scheme
                and not parsed_destination.path.startswith("//")
                and "\\" not in parsed_destination.path
            ):
                return redirect(destination)
            return redirect(url_for("web.index"))
        return render_template("login.html", error="Invalid username or password."), 401
    return render_template("login.html", error=None)


@web.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("web.login"))


@web.get("/")
def index():
    return render_template("index.html")


@web.get("/analytics")
def analytics():
    return render_template("analytics.html")


@web.get("/configuration")
def configuration():
    return render_template(
        "configuration.html",
        csrf_token=session.setdefault("csrf_token", secrets.token_urlsafe(32)),
    )


@web.get("/api/cameras")
def cameras():
    return jsonify(_service().camera_list())


@web.get("/api/cameras/<camera_id>/snapshot")
def camera_snapshot(camera_id: str):
    worker = _service().workers.get(camera_id)
    if worker is None:
        abort(404)
    frame = worker.get_frame()
    if frame is None:
        abort(503, description="No camera image is currently available.")
    return current_app.response_class(
        frame,
        mimetype="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@web.get("/api/system/memory")
def process_memory():
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        resident_line = next(line for line in status.splitlines() if line.startswith("VmRSS:"))
        memory_kib = int(resident_line.split()[1])
    except (OSError, StopIteration, ValueError, IndexError):
        LOGGER.exception("Unable to read current process resident memory.")
        return jsonify({"description": "Current process memory usage is unavailable."}), 503
    memory_bytes = memory_kib * 1024
    return jsonify({
        "rss_bytes": memory_bytes,
        "rss_megabytes": round(memory_bytes / (1024 * 1024), 1),
    })


def _require_csrf_token() -> None:
    expected = session.get("csrf_token", "")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not expected or not hmac.compare_digest(expected, supplied):
        abort(403, description="A valid CSRF token is required.")


def _validate_email_notification_configuration(payload: dict) -> dict:
    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("Email notifications enabled must be a boolean.")
    text_fields = ("smtp_host", "from_email", "to_email", "username", "password", "security")
    if any(not isinstance(payload.get(key, ""), str) for key in text_fields):
        raise ValueError("SMTP settings must be text values.")
    smtp_host = payload.get("smtp_host", "").strip()
    from_email = payload.get("from_email", "").strip()
    to_email = payload.get("to_email", "").strip()
    username = payload.get("username", "").strip()
    password = payload.get("password", "")
    security = payload.get("security", "starttls")
    try:
        raw_port = payload.get("smtp_port", 587)
        raw_cooldown = payload.get("cooldown_minutes", 60)
        if (
            isinstance(raw_port, bool)
            or isinstance(raw_cooldown, bool)
            or (isinstance(raw_port, float) and not raw_port.is_integer())
            or (isinstance(raw_cooldown, float) and not raw_cooldown.is_integer())
        ):
            raise ValueError
        smtp_port = int(raw_port)
        cooldown_minutes = int(raw_cooldown)
    except (TypeError, ValueError) as error:
        raise ValueError("SMTP port and alert cooldown must be integers.") from error
    if not 1 <= smtp_port <= 65535:
        raise ValueError("SMTP port must be between 1 and 65535.")
    if not 0 <= cooldown_minutes <= 10080:
        raise ValueError("Alert cooldown must be between 0 and 10080 minutes.")
    if security not in {"none", "starttls", "ssl"}:
        raise ValueError("SMTP security must be none, starttls, or ssl.")
    if username and not password:
        existing = _database().load_configuration().get("email_notifications", {})
        if username == existing.get("username"):
            password = existing.get("password", "")
    if bool(username) != bool(password):
        raise ValueError("Provide both SMTP username and password, or neither.")
    for label, address in (("From", from_email), ("To", to_email)):
        if address and (
            parseaddr(address)[1] != address
            or "@" not in address
            or any(character.isspace() for character in address)
        ):
            raise ValueError(f"{label} email address is invalid.")
    if enabled and (
        not smtp_host or any(character.isspace() for character in smtp_host)
        or not from_email or not to_email
    ):
        raise ValueError(
            "Enabled email notifications require an SMTP host, From address, and To address."
        )
    return {
        "enabled": enabled,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "security": security,
        "username": username,
        "password": password,
        "from_email": from_email,
        "to_email": to_email,
        "cooldown_minutes": cooldown_minutes,
    }


def _validate_camera_notification_preferences(
    payload: list, camera_ids: set[str]
) -> list[dict]:
    preferences = []
    seen = set()
    for item in payload:
        if not isinstance(item, dict):
            raise ValueError("Each camera notification preference must be an object.")
        camera_id = item.get("camera_id")
        if not isinstance(camera_id, str) or camera_id not in camera_ids:
            raise ValueError("Notification preferences must reference a configured camera.")
        if camera_id in seen:
            raise ValueError("Each camera can have only one notification preference.")
        seen.add(camera_id)
        values = {}
        for key in (
            "notify_person", "notify_vehicle", "record_animal",
            "notify_towards_camera", "notify_lower_right",
        ):
            value = item.get(key, key == "record_animal")
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean.")
            values[key] = value
        try:
            legacy_threshold = float(item.get("towards_camera_y", 0.7))
            hot_zone = {
                "hot_zone_x1": float(item.get("hot_zone_x1", 0.0)),
                "hot_zone_y1": float(item.get("hot_zone_y1", legacy_threshold * 100)),
                "hot_zone_x2": float(item.get("hot_zone_x2", 100.0)),
                "hot_zone_y2": float(item.get("hot_zone_y2", 100.0)),
            }
        except (TypeError, ValueError) as error:
            raise ValueError("Hot-zone coordinates must be numbers.") from error
        if not all(math.isfinite(value) and 0 <= value <= 100 for value in hot_zone.values()):
            raise ValueError("Hot-zone coordinates must be between 0 and 100 percent.")
        if (
            hot_zone["hot_zone_x1"] >= hot_zone["hot_zone_x2"]
            or hot_zone["hot_zone_y1"] >= hot_zone["hot_zone_y2"]
        ):
            raise ValueError("Hot-zone start coordinates must be less than the end coordinates.")
        normalized_hot_zone = {
            key: value / 100 for key, value in hot_zone.items()
        }
        preferences.append({
            "camera_id": camera_id,
            **values,
            **normalized_hot_zone,
            "towards_camera_y": legacy_threshold,
        })
    for camera_id in camera_ids - seen:
        preferences.append({"camera_id": camera_id})
    return preferences


def _validate_whatsapp_notification_configuration(payload: dict) -> dict:
    enabled = payload.get("enabled", False)
    phone_number = payload.get("phone_number", "")
    raw_cooldown = payload.get("cooldown_minutes", 60)
    if not isinstance(enabled, bool):
        raise ValueError("WhatsApp notifications enabled must be a boolean.")
    if not isinstance(phone_number, str):
        raise ValueError("WhatsApp phone number must be text.")
    phone_number = phone_number.strip()
    if phone_number and re.fullmatch(r"\+[1-9][0-9]{7,14}", phone_number) is None:
        raise ValueError("WhatsApp phone number must use international E.164 format.")
    if (
        isinstance(raw_cooldown, bool)
        or (isinstance(raw_cooldown, float) and not raw_cooldown.is_integer())
    ):
        raise ValueError("WhatsApp alert cooldown must be an integer.")
    try:
        cooldown_minutes = int(raw_cooldown)
    except (TypeError, ValueError) as error:
        raise ValueError("WhatsApp alert cooldown must be an integer.") from error
    if not 0 <= cooldown_minutes <= 10080:
        raise ValueError("WhatsApp alert cooldown must be between 0 and 10080 minutes.")
    if enabled and not phone_number:
        raise ValueError("Enabled WhatsApp notifications require a phone number.")
    return {
        "enabled": enabled,
        "phone_number": phone_number,
        "cooldown_minutes": cooldown_minutes,
    }


def _validate_notification_schedule(payload: dict) -> dict:
    if payload.get("timezone", "local") != "local":
        raise ValueError("Notification schedule timezone must be local.")
    hours_by_weekday = payload.get("hours_by_weekday")
    expected_days = {str(day) for day in range(7)}
    if not isinstance(hours_by_weekday, dict) or set(hours_by_weekday) != expected_days:
        raise ValueError("Notification schedule must include all seven weekdays.")

    validated_hours = {}
    for day in sorted(expected_days, key=int):
        raw_hours = hours_by_weekday[day]
        if not isinstance(raw_hours, list):
            raise ValueError("Each weekday's allowed hours must be a list.")
        if any(
            isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23
            for hour in raw_hours
        ):
            raise ValueError("Notification hours must be integers from 0 to 23.")
        if len(set(raw_hours)) != len(raw_hours):
            raise ValueError("A notification hour cannot be repeated for a weekday.")
        validated_hours[day] = sorted(raw_hours)
    return {"timezone": "local", "hours_by_weekday": validated_hours}


@web.get("/api/configuration")
def configuration_data():
    persisted = _database().load_configuration()
    settings = _settings().with_persisted_configuration(persisted)
    stored_cameras = persisted.get("cameras", [])
    cameras_data = [
        {
            "id": camera["id"],
            "name": camera["name"],
            "host": camera["host"],
            "port": camera["port"],
            "username": camera["username"],
            "password_set": bool(camera["password"]),
            "path": camera["path"],
        }
        for camera in stored_cameras
    ]
    email_config = persisted.get("email_notifications", {})
    email_config["password_set"] = bool(email_config.get("password"))
    email_config.pop("password", None)
    camera_preferences = [
        {
            "camera_id": item["camera_id"],
            "notify_person": bool(item["notify_person"]),
            "notify_vehicle": bool(item["notify_vehicle"]),
            "record_animal": bool(item["record_animal"]),
            "notify_towards_camera": bool(item["notify_towards_camera"]),
            "notify_lower_right": bool(item["notify_lower_right"]),
            "towards_camera_y": item["towards_camera_y"],
            "hot_zone_x1": round(item["hot_zone_x1"] * 100, 2),
            "hot_zone_y1": round(item["hot_zone_y1"] * 100, 2),
            "hot_zone_x2": round(item["hot_zone_x2"] * 100, 2),
            "hot_zone_y2": round(item["hot_zone_y2"] * 100, 2),
        }
        for item in persisted.get("camera_notification_preferences", [])
    ]
    return jsonify({
        "settings": {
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
        "cameras": cameras_data,
        "email_notifications": email_config,
        "whatsapp_notifications": persisted.get(
            "whatsapp_notifications",
            {"enabled": False, "phone_number": "", "cooldown_minutes": 60},
        ),
        "notification_schedule": persisted.get(
            "notification_schedule",
            {
                "timezone": "local",
                "hours_by_weekday": {
                    str(day): list(range(24))
                    for day in range(7)
                },
            },
        ),
        "camera_notification_preferences": camera_preferences,
    })


@web.put("/api/configuration")
def save_configuration():
    _require_csrf_token()
    payload = request.get_json()
    if not isinstance(payload, dict):
        abort(400, description="Configuration must be a JSON object.")
    settings_payload = payload.get("settings")
    cameras_payload = payload.get("cameras")
    email_payload = payload.get("email_notifications")
    whatsapp_payload = payload.get("whatsapp_notifications")
    notification_schedule_payload = payload.get("notification_schedule")
    camera_preferences_payload = payload.get("camera_notification_preferences")
    if (
        not isinstance(settings_payload, dict)
        or not isinstance(cameras_payload, list)
        or (email_payload is not None and not isinstance(email_payload, dict))
        or (
            whatsapp_payload is not None
            and not isinstance(whatsapp_payload, dict)
        )
        or (
            notification_schedule_payload is not None
            and not isinstance(notification_schedule_payload, dict)
        )
        or (
            camera_preferences_payload is not None
            and not isinstance(camera_preferences_payload, list)
        )
    ):
        abort(400, description="Configuration must include valid settings and a camera list.")
    try:
        updated = _settings().with_persisted_configuration({
            "settings": settings_payload,
            "cameras": cameras_payload,
        })
    except (TypeError, ValueError) as error:
        abort(400, description=str(error))
    if email_payload is not None:
        try:
            email_config = _validate_email_notification_configuration(email_payload)
        except ValueError as error:
            abort(400, description=str(error))
    else:
        email_config = _database().load_configuration().get("email_notifications", {})
    if whatsapp_payload is not None:
        try:
            whatsapp_config = _validate_whatsapp_notification_configuration(
                whatsapp_payload
            )
        except ValueError as error:
            abort(400, description=str(error))
    else:
        whatsapp_config = _database().load_configuration().get(
            "whatsapp_notifications",
            {"enabled": False, "phone_number": "", "cooldown_minutes": 60},
        )
    if notification_schedule_payload is not None:
        try:
            notification_schedule = _validate_notification_schedule(
                notification_schedule_payload
            )
        except ValueError as error:
            abort(400, description=str(error))
    else:
        notification_schedule = _database().load_configuration().get(
            "notification_schedule"
        )
    try:
        camera_preferences = _validate_camera_notification_preferences(
            camera_preferences_payload or [],
            {camera.id for camera in updated.cameras},
        )
    except ValueError as error:
        abort(400, description=str(error))
    runtime_values = {
        "model_path": updated.model_path,
        "yolo_confidence": updated.yolo_confidence,
        "capture_fps": updated.capture_fps,
        "inference_interval": updated.inference_interval,
        "motion_threshold": updated.motion_threshold,
        "event_max_seconds": updated.event_max_seconds,
        "event_absence_seconds": updated.event_absence_seconds,
        "audio_enabled": updated.audio_enabled,
        "ffmpeg_path": updated.ffmpeg_path,
    }
    camera_values = [
        {
            "id": camera.id,
            "name": camera.name,
            "host": camera.host,
            "port": camera.port,
            "username": camera.username,
            "password": camera.password,
            "path": camera.path,
        }
        for camera in updated.cameras
    ]
    _database().save_configuration(
        runtime_values,
        camera_values,
        email_config,
        camera_preferences if camera_preferences_payload is not None else None,
        whatsapp_config,
        notification_schedule,
    )
    service = current_app.extensions.get("surveillance_service")
    notification_service = getattr(service, "notifications", None)
    if notification_service is not None:
        notification_service.reload_configuration()
    return jsonify({"saved": True, "restart_required": True})


@web.get("/api/notifications/whatsapp/status")
def whatsapp_notification_status():
    try:
        response = jsonify(get_whatsapp_bridge_status())
        response.headers["Cache-Control"] = "no-store"
        return response
    except RuntimeError as error:
        LOGGER.debug("WhatsApp bridge status unavailable: %s", error)
        response = jsonify({
            "ready": False,
            "state": "unavailable",
            "qr_data_url": None,
            "description": str(error),
        })
        response.headers["Cache-Control"] = "no-store"
        return response, 503


@web.post("/api/notifications/whatsapp/test")
def send_whatsapp_test_message():
    _require_csrf_token()
    payload = request.get_json()
    if not isinstance(payload, dict):
        abort(400, description="A WhatsApp recipient number is required.")
    phone_number = payload.get("phone_number")
    if (
        not isinstance(phone_number, str)
        or re.fullmatch(r"\+[1-9][0-9]{7,14}", phone_number.strip()) is None
    ):
        abort(400, description="Enter a valid international WhatsApp number first.")
    if not send_whatsapp_message(
        phone_number.strip(),
        "Watchtower test message: WhatsApp notifications are configured for this number.",
    ):
        return jsonify({
            "sent": False,
            "description": "Unable to send the test message. Check the WhatsApp bridge connection and logs.",
        }), 502
    return jsonify({"sent": True, "description": "Test message sent to the configured number."})


@web.post("/api/system/restart")
def restart_application():
    _require_csrf_token()
    try:
        subprocess.run(
            [
                "/usr/bin/sudo", "-n", "/usr/bin/systemctl", "start", "--no-block",
                "surveillance-camera-restart.service",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.CalledProcessError as error:
        stderr = (error.stderr or "").strip()
        LOGGER.error(
            "Unable to queue systemd application restart: exit_code=%s stderr=%s",
            error.returncode,
            stderr or "(empty)",
        )
        return jsonify({
            "description": (
                "Unable to queue restart. Confirm surveillance-camera-restart.service "
                "and its documented sudoers permission are installed."
            )
        }), 503
    except (OSError, subprocess.SubprocessError) as error:
        LOGGER.error("Unable to queue systemd application restart: %s", error)
        return jsonify({
            "description": (
                "Unable to queue restart. Confirm surveillance-camera-restart.service "
                "and its documented sudoers permission are installed."
            )
        }), 503
    _signal_live_streams()
    return jsonify({"restart_queued": True}), 202


@web.get("/api/dates")
def dates():
    return jsonify(_database().list_dates())


@web.get("/api/events/timeline")
def event_timeline():
    date = _event_date(required=False)
    categories = _event_categories()
    time_bounds = _event_time_bounds(date)
    if time_bounds is None and date is None:
        abort(400, description="date or time bounds are required")
    counts, person_counts = _database().event_time_activity(
        date, categories, time_bounds
    )
    if time_bounds is None and date is not None:
        day_start = datetime.strptime(date, "%Y-%m-%d").astimezone()
        next_day = (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=1)).astimezone()
        response_bounds = (
            day_start.isoformat(timespec="seconds"),
            next_day.isoformat(timespec="seconds"),
        )
    else:
        response_bounds = time_bounds
    return jsonify({
        "bins": counts,
        "person_bins": person_counts,
        "total": sum(counts),
        "bin_minutes": 30,
        "from_time": response_bounds[0] if response_bounds else None,
        "to_time": response_bounds[1] if response_bounds else None,
        "timezone": server_timezone_name(),
    })


@web.get("/api/statistics")
def statistics():
    return jsonify(_database().surveillance_statistics())


@web.get("/api/analytics")
def analytics_data():
    try:
        days = int(request.args.get("days", "30"))
    except ValueError:
        abort(400, description="days must be one of 7, 30, 90, or 365")
    if days not in {7, 30, 90, 365}:
        abort(400, description="days must be one of 7, 30, 90, or 365")
    camera_id = request.args.get("camera_id") or None
    try:
        report = _database().analytics_report(days, camera_id)
    except ValueError as error:
        abort(400, description=str(error))
    return jsonify(report)


@web.get("/api/analytics/day")
def analytics_day():
    date = _event_date()
    if date is None:
        abort(400, description="date is required")
    parsed_date = datetime.strptime(date, "%Y-%m-%d").date()
    today = datetime.now().astimezone().date()
    if parsed_date > today or (today - parsed_date).days >= 365:
        abort(400, description="date must be within the last 365 days and not in the future")
    activity = _database().analytics_day_activity(
        date, request.args.get("camera_id") or None
    )
    return jsonify(activity)


@web.get("/api/analytics/recordings")
def analytics_recordings():
    camera_id = request.args.get("camera_id") or None
    categories = _event_categories()
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")
    hour_value = request.args.get("hour")
    local_date = request.args.get("local_date")
    bin_index_value = request.args.get("bin_index")
    from_time = request.args.get("from_time")
    to_time = request.args.get("to_time")

    if local_date is not None or bin_index_value is not None:
        if (
            local_date is None or bin_index_value is None
            or from_date is not None or to_date is not None
            or from_time is not None or to_time is not None
            or hour_value is not None
        ):
            abort(400, description="local_date and bin_index must be provided together")
        try:
            local_day = datetime.strptime(local_date, "%Y-%m-%d").date()
            bin_index = int(bin_index_value)
        except ValueError:
            abort(400, description="local_date must use YYYY-MM-DD and bin_index must be an integer")
        if (
            local_day.strftime("%Y-%m-%d") != local_date
            or (datetime.now().astimezone().date() - local_day).days >= 365
            or local_day > datetime.now().astimezone().date()
            or not 0 <= bin_index < 48
        ):
            abort(400, description="local date or half-hour bin is outside the supported range")
        records = _database().analytics_recordings(
            from_date=local_date,
            bin_index=bin_index,
            camera_id=camera_id,
            categories=categories,
        )
    elif hour_value is not None:
        if from_date is None or to_date is None or from_time is not None or to_time is not None:
            abort(400, description="hour requires from_date and to_date only")
        try:
            start_date = datetime.strptime(from_date, "%Y-%m-%d").date()
            end_date = datetime.strptime(to_date, "%Y-%m-%d").date()
            hour = int(hour_value)
        except ValueError:
            abort(400, description="date bounds must use YYYY-MM-DD and hour must be an integer")
        if (
            start_date.strftime("%Y-%m-%d") != from_date
            or end_date.strftime("%Y-%m-%d") != to_date
            or start_date > end_date
            or (end_date - start_date).days >= 365
            or end_date > datetime.now().astimezone().date()
            or not 0 <= hour <= 23
        ):
            abort(400, description="date bounds or local hour are outside the supported range")
        records = _database().analytics_recordings(
            from_date=from_date,
            to_date=to_date,
            hour=hour,
            camera_id=camera_id,
            categories=categories,
        )
    else:
        if from_date is not None or to_date is not None or from_time is None or to_time is None:
            abort(400, description="from_time and to_time are required")
        try:
            start = datetime.fromisoformat(from_time)
            end = datetime.fromisoformat(to_time)
        except ValueError:
            abort(400, description="from_time and to_time must be ISO datetimes")
        if (
            start.tzinfo is None or end.tzinfo is None or end <= start
            or end - start > timedelta(hours=1)
        ):
            abort(400, description="time bounds must be timezone-aware and span at most one hour")
        records = _database().analytics_recordings(
            from_time=start.isoformat(timespec="seconds"),
            to_time=end.isoformat(timespec="seconds"),
            camera_id=camera_id,
            categories=categories,
        )

    storage = _settings().storage_dir.resolve()
    for record in records:
        record["video_url"] = None
        record["availability"] = "removed" if not record.pop("active") else "missing"
        if record["availability"] == "missing":
            path = (storage / record.pop("video_path")).resolve()
            if path.is_relative_to(storage) and path.is_file():
                record["availability"] = "available"
                record["video_url"] = url_for("web.video", event_id=record["id"])
            else:
                LOGGER.warning("Recording %s has no accessible media file.", record["id"])
        else:
            record.pop("video_path")
    return jsonify({"recordings": records, "total": len(records)})


@web.get("/api/events")
def events():
    date = _event_date(required=False)
    time_bounds = _event_time_bounds(date)
    if date is None and time_bounds is None:
        abort(400, description="date or time bounds are required")
    try:
        limit = int(request.args.get("limit", "24"))
    except ValueError:
        abort(400, description="limit must be an integer")
    if not 1 <= limit <= 60:
        abort(400, description="limit must be between 1 and 60")
    categories = _event_categories()
    time_range = _event_time_range() if time_bounds is None else None
    before_time = request.args.get("before_time")
    before_id_value = request.args.get("before_id")
    before = None
    if before_time is not None or before_id_value is not None:
        try:
            before_id = int(before_id_value or "")
            before_date = datetime.fromisoformat(before_time or "")
        except ValueError:
            abort(400, description="before_time and before_id must form a valid cursor")
        if (
            before_date.tzinfo is None
            or (date is not None and before_date.astimezone().strftime("%Y-%m-%d") != date)
            or before_id < 1
        ):
            abort(400, description="cursor must reference an event in the requested date or time window")
        before = (before_time, before_id)

    database = _database()
    records = database.list_events(
        date, limit + 1, before, categories, time_range, time_bounds
    )
    has_more = len(records) > limit
    records = records[:limit]
    for event in records:
        event["thumbnail_url"] = url_for("web.thumbnail", event_id=event["id"])
        event["video_url"] = url_for("web.video", event_id=event["id"])
    return jsonify({
        "events": records,
        "total": database.count_events(date, categories, time_range, time_bounds),
        "has_more": has_more,
    })


@web.get("/live/<camera_id>")
def live(camera_id: str):
    worker = _service().workers.get(camera_id)
    if worker is None:
        abort(404)
    stop_event = threading.Event()
    streams = current_app.extensions.setdefault("live_streams", set())
    streams_lock = current_app.extensions.setdefault("live_streams_lock", threading.Lock())
    with streams_lock:
        streams.add(stop_event)

    def frames():
        try:
            while not stop_event.is_set():
                frame = worker.get_frame()
                if frame is None:
                    stop_event.wait(0.25)
                    continue
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
                stop_event.wait(1 / _settings().capture_fps)
        finally:
            with streams_lock:
                streams.discard(stop_event)

    return current_app.response_class(
        stream_with_context(frames()), mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


def _event_file(event_id: int, column: str) -> Path:
    event = _database().get_event(event_id)
    if event is None:
        abort(404)
    storage = _settings().storage_dir.resolve()
    path = (storage / event[column]).resolve()
    if not path.is_relative_to(storage) or not path.is_file():
        LOGGER.error("Event %s references a missing or invalid media file.", event_id)
        abort(404)
    return path


@web.get("/media/<int:event_id>/video")
def video(event_id: int):
    return send_file(_event_file(event_id, "video_path"), mimetype="video/mp4", conditional=True)


@web.get("/media/<int:event_id>/thumbnail")
def thumbnail(event_id: int):
    return send_file(_event_file(event_id, "thumbnail_path"), mimetype="image/jpeg", conditional=True)
