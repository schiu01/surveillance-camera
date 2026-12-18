import os
from dataclasses import asdict

from flask import Flask, abort

from surveillance.config import PUBLISHED_PASSWORDS, Settings, check_secret_key
from surveillance.database import EventDatabase
from surveillance.logging_config import configure_logging
from surveillance.web import web


def create_app(start_cameras: bool = True) -> Flask:
    settings = Settings.from_env()
    if not settings.secret_key or not settings.app_username or not settings.app_password:
        raise RuntimeError(
            "Set FLASK_SECRET_KEY, APP_USERNAME, and APP_PASSWORD before starting the application."
        )
    check_secret_key(settings.secret_key)
    if settings.app_password in PUBLISHED_PASSWORDS:
        raise RuntimeError("APP_PASSWORD is the example value from .env.example; choose your own.")
    settings.storage_dir.mkdir(parents=True, exist_ok=True)
    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    configure_logging(settings.storage_dir)

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
        static_url_path="/surveillance-camera/static",
    )
    app.config.update(
        SECRET_KEY=settings.secret_key,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "0").lower() in {"1", "true", "yes"},
        PERMANENT_SESSION_LIFETIME=12 * 60 * 60,
    )
    database = EventDatabase(settings.database_path)
    database.initialize_configuration(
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
        [asdict(camera) for camera in settings.cameras],
    )
    settings = settings.with_persisted_configuration(database.load_configuration())
    app.extensions["surveillance_settings"] = settings
    app.extensions["surveillance_database"] = database
    app.register_blueprint(web)

    @app.get("/")
    def forbidden_root():
        abort(403)

    if start_cameras:
        from surveillance.camera import CameraService

        service = CameraService(settings, database)
        service.start()
        app.extensions["surveillance_service"] = service

        import atexit
        atexit.register(service.stop)
    return app


app = create_app()
