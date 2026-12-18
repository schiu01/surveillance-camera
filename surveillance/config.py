import json
import math
import os
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class CameraConfig:
    id: str
    name: str
    host: str
    username: str
    password: str
    path: str
    port: int = 554

    @property
    def rtsp_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        credentials = ""
        if self.username or self.password:
            credentials = f"{quote(self.username, safe='')}:{quote(self.password, safe='')}@"
        path = self.path if self.path.startswith("/") else f"/{self.path}"
        return f"rtsp://{credentials}{host}:{self.port}{path}"


@dataclass(frozen=True)
class Settings:
    cameras: tuple[CameraConfig, ...]
    storage_dir: Path
    database_path: Path
    model_path: str
    yolo_confidence: float
    secret_key: str
    app_username: str
    app_password: str
    capture_fps: float
    inference_interval: float
    motion_threshold: float
    event_max_seconds: float
    event_absence_seconds: float
    audio_enabled: bool
    ffmpeg_path: str

    @classmethod
    def from_env(cls) -> "Settings":
        raw_cameras = json.loads(os.getenv("CAMERAS_JSON", "[]"))
        cameras = _parse_cameras(raw_cameras)

        storage_dir = Path(os.getenv("SURVEILLANCE_STORAGE", "./data")).expanduser().resolve()
        database_path = Path(os.getenv("SURVEILLANCE_DATABASE", str(storage_dir / "surveillance.sqlite3"))).expanduser().resolve()
        yolo_confidence = float(os.getenv("YOLO_CONFIDENCE", "0.75"))
        if not 0.0 <= yolo_confidence <= 1.0:
            raise ValueError("YOLO_CONFIDENCE must be between 0.0 and 1.0.")
        return cls(
            cameras=cameras,
            storage_dir=storage_dir,
            database_path=database_path,
            model_path=os.getenv("YOLO_MODEL", "yolov8n.pt"),
            yolo_confidence=yolo_confidence,
            secret_key=os.getenv("FLASK_SECRET_KEY", ""),
            app_username=os.getenv("APP_USERNAME", ""),
            app_password=os.getenv("APP_PASSWORD", ""),
            capture_fps=max(1.0, float(os.getenv("CAPTURE_FPS", "8"))),
            inference_interval=max(0.1, float(os.getenv("INFERENCE_INTERVAL", "0.5"))),
            motion_threshold=min(1.0, max(0.001, float(os.getenv("MOTION_THRESHOLD", "0.015")))),
            event_max_seconds=min(25.0, max(1.0, float(os.getenv("EVENT_MAX_SECONDS", "25")))),
            event_absence_seconds=max(3.0, float(os.getenv("EVENT_ABSENCE_SECONDS", "3"))),
            audio_enabled=os.getenv("AUDIO_CAPTURE", "1").lower() in {"1", "true", "yes"},
            ffmpeg_path=os.getenv("FFMPEG_PATH", "ffmpeg"),
        )

    def with_persisted_configuration(self, configuration: dict) -> "Settings":
        if not configuration:
            return self
        values = configuration["settings"]
        cameras = _parse_cameras(configuration["cameras"])
        try:
            yolo_confidence = float(values["yolo_confidence"])
            capture_fps = float(values["capture_fps"])
            inference_interval = float(values["inference_interval"])
            motion_threshold = float(values["motion_threshold"])
            event_max_seconds = float(values["event_max_seconds"])
            event_absence_seconds = float(values["event_absence_seconds"])
            audio_enabled = _parse_bool(values["audio_enabled"])
            model_path = str(values["model_path"]).strip()
            ffmpeg_path = str(values["ffmpeg_path"]).strip()
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Stored application configuration is invalid.") from error
        if (
            not all(math.isfinite(value) for value in (
                yolo_confidence, capture_fps, inference_interval, motion_threshold,
                event_max_seconds, event_absence_seconds,
            ))
            or not 0 <= yolo_confidence <= 1
            or capture_fps < 1
            or inference_interval < 0.1
            or not 0.001 <= motion_threshold <= 1
            or not 1 <= event_max_seconds <= 25
            or event_absence_seconds < 3
            or not model_path
            or not ffmpeg_path
        ):
            raise ValueError("Stored application configuration is outside supported limits.")
        return replace(
            self,
            cameras=cameras,
            model_path=model_path,
            yolo_confidence=yolo_confidence,
            capture_fps=capture_fps,
            inference_interval=inference_interval,
            motion_threshold=motion_threshold,
            event_max_seconds=event_max_seconds,
            event_absence_seconds=event_absence_seconds,
            audio_enabled=audio_enabled,
            ffmpeg_path=ffmpeg_path,
        )


def _parse_cameras(raw_cameras: object) -> tuple[CameraConfig, ...]:
    if not isinstance(raw_cameras, list):
        raise ValueError("Camera configuration must be a JSON array.")
    cameras = []
    seen_ids = set()
    for item in raw_cameras:
        if not isinstance(item, dict):
            raise ValueError("Each camera configuration must be an object.")
        try:
            camera_id = str(item["id"]).strip()
            camera = CameraConfig(
                id=camera_id,
                name=str(item.get("name") or camera_id).strip(),
                host=str(item["host"]).strip(),
                username=str(item.get("username") or ""),
                password=str(item.get("password") or ""),
                path=str(item["path"]).strip(),
                port=int(item.get("port", 554)),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("Each camera needs a valid id, host, path, and port.") from error
        if (
            not camera.id
            or any(
                char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
                for char in camera.id
            )
        ):
            raise ValueError(f"Invalid camera id: {camera.id!r}")
        if camera.id in seen_ids:
            raise ValueError(f"Duplicate camera id: {camera.id!r}")
        if (
            not camera.name or not camera.host or not camera.path
            or any(char.isspace() for char in camera.host)
            or "@" in camera.host
            or not 1 <= camera.port <= 65535
        ):
            raise ValueError(f"Invalid connection settings for camera {camera.id!r}.")
        seen_ids.add(camera.id)
        cameras.append(camera)
    return tuple(cameras)


def _parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value in (0, 1, "0", "1"):
        return value in (1, "1")
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    raise ValueError("Expected a boolean setting.")


# Example values that have been published; a key equal to one of them signs nothing.
PUBLISHED_SECRET_KEYS = {"replace-with-a-long-random-secret", "change-me", "changeme", "secret"}
MIN_SECRET_KEY_LENGTH = 32
PUBLISHED_PASSWORDS = {"replace-with-a-strong-password"}


def check_secret_key(secret_key: str) -> None:
    """Refuse a session-signing key that someone else could know or guess.

    Whoever knows the key can sign a session cookie and be signed in without a password.
    """
    if secret_key.strip().lower() in PUBLISHED_SECRET_KEYS or len(secret_key) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f"FLASK_SECRET_KEY must be a private random value of at least {MIN_SECRET_KEY_LENGTH} "
            "characters. Generate one with: python3 -c 'import secrets; print(secrets.token_urlsafe(48))'"
        )
