import logging
import os
import shutil
import threading
import time
from collections import deque

import cv2

from surveillance.audio import AudioCapture
from surveillance.config import CameraConfig, Settings
from surveillance.database import EventDatabase
from surveillance.detection import Detection, MotionDetector, ObjectDetector, annotate
from surveillance.notifications import EmailNotificationService
from surveillance.recorder import (
    ClipFinalizer, EventRecorder, FrameSample, resolve_h264_encoder,
)

LOGGER = logging.getLogger(__name__)


class CameraWorker:
    def __init__(
        self,
        camera: CameraConfig,
        settings: Settings,
        database: EventDatabase,
        detector: ObjectDetector,
        finalizer: ClipFinalizer,
        video_encoder: str,
        notifications: EmailNotificationService,
    ):
        self.camera = camera
        self.settings = settings
        self.detector = detector
        self.finalizer = finalizer
        self.notifications = notifications
        preferences = {
            item["camera_id"]: item
            for item in database.load_configuration().get(
                "camera_notification_preferences", []
            )
        }
        self.record_animal = bool(
            preferences.get(camera.id, {}).get("record_animal", True)
        )
        self.motion = MotionDetector(settings.motion_threshold)
        self.audio = AudioCapture(camera.rtsp_url, settings.ffmpeg_path) if settings.audio_enabled else None
        self.recorder = EventRecorder(
            camera, settings, database, finalizer.executor, self.audio, video_encoder
        )
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"camera-{camera.id}")
        self.frame_lock = threading.Lock()
        self.latest_jpeg: bytes | None = None
        self.status_lock = threading.Lock()
        self.status = {"state": "starting", "last_error": None, "last_frame": None}

    def start(self) -> None:
        LOGGER.info("Starting camera worker camera_id=%s", self.camera.id)
        if self.audio:
            self.audio.start()
        self.thread.start()

    def stop(self) -> None:
        LOGGER.info("Stopping camera worker camera_id=%s", self.camera.id)
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)
        self.recorder.abort()
        if self.audio:
            self.audio.stop()

    def get_frame(self) -> bytes | None:
        with self.frame_lock:
            return self.latest_jpeg

    def get_status(self) -> dict[str, str | None]:
        with self.status_lock:
            return dict(self.status)

    def _set_status(self, state: str, error: str | None = None) -> None:
        with self.status_lock:
            self.status.update(state=state, last_error=error)

    def _run(self) -> None:
        interval = 1.0 / self.settings.capture_fps
        while not self.stop_event.is_set():
            LOGGER.info("Opening RTSP capture camera_id=%s", self.camera.id)
            capture = cv2.VideoCapture(self.camera.rtsp_url, cv2.CAP_FFMPEG)
            capture.set(cv2.CAP_PROP_BUFFERSIZE, 2)
            if not capture.isOpened():
                capture.release()
                LOGGER.warning("Unable to open RTSP capture camera_id=%s; retrying", self.camera.id)
                self._set_status("disconnected", "Unable to open the RTSP stream.")
                self.stop_event.wait(3)
                continue
            self._set_status("connected")
            LOGGER.info(
                "RTSP capture connected camera_id=%s resolution=%sx%s source_fps=%.2f",
                self.camera.id,
                int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                capture.get(cv2.CAP_PROP_FPS),
            )
            last_inference = 0.0
            last_detections: list[Detection] = []
            last_moving_detections: list[Detection] = []
            last_sample = 0.0
            last_health_log = time.monotonic()
            sampled_frames = 0
            buffer: deque[FrameSample] = deque()
            try:
                while not self.stop_event.is_set():
                    ok, frame = capture.read()
                    if not ok or frame is None:
                        LOGGER.warning("RTSP capture stopped returning frames camera_id=%s", self.camera.id)
                        self._set_status("reconnecting", "RTSP stream stopped returning frames.")
                        break
                    now = time.monotonic()
                    if now - last_sample < interval:
                        continue
                    last_sample = now
                    sampled_frames += 1
                    captured_wall_time = time.time()
                    motion = self.motion.has_motion(frame)
                    if (motion or self.recorder.active) and now - last_inference >= self.settings.inference_interval:
                        last_detections = self.detector.detect(frame)
                        last_inference = now
                        last_moving_detections = self.notifications.observe_detections(
                            self.camera.id,
                            self.camera.name,
                            last_detections,
                            frame.shape[1],
                            frame.shape[0],
                            frame,
                            time.strftime(
                                "%Y-%m-%dT%H:%M:%SZ",
                                time.gmtime(captured_wall_time),
                            ),
                        )
                    detections = last_detections if self.recorder.active and now - last_inference < self.settings.inference_interval * 1.5 else (
                        last_detections if motion and now - last_inference < self.settings.inference_interval * 1.5 else []
                    )
                    moving_detections = (
                        last_moving_detections
                        if now - last_inference
                        < self.settings.inference_interval * 1.5
                        else []
                    )
                    moving_recording_detections = [
                        detection for detection in moving_detections
                        if self.record_animal or detection.category != "animal"
                    ]
                    present_recording_detections = [
                        detection for detection in detections
                        if self.record_animal or detection.category != "animal"
                    ]
                    annotated = annotate(frame, detections) if detections else frame
                    encoded, jpeg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 75])
                    if not encoded:
                        continue
                    jpeg_bytes = jpeg.tobytes()
                    with self.frame_lock:
                        self.latest_jpeg = jpeg_bytes
                    with self.status_lock:
                        self.status["last_frame"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured_wall_time))
                    sample = FrameSample(
                        now, jpeg_bytes,
                        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured_wall_time)),
                    )

                    if self.recorder.active:
                        self.recorder.write(sample, present_recording_detections)
                        if self.recorder.should_finish(now):
                            self.recorder.finish(now)
                            buffer.clear()
                    else:
                        buffer.append(sample)
                        while buffer and now - buffer[0].monotonic_time > 3:
                            buffer.popleft()
                        if moving_recording_detections:
                            self.recorder.start(
                                list(buffer), moving_recording_detections
                            )
                    if self.recorder.should_finish(now):
                        self.recorder.finish(now)
                        buffer.clear()
                    if now - last_health_log >= 60:
                        LOGGER.info(
                            "RTSP capture healthy camera_id=%s sampled_frames=%s interval_seconds=60",
                            self.camera.id,
                            sampled_frames,
                        )
                        last_health_log = now
                        sampled_frames = 0
            except Exception as error:
                LOGGER.exception("Camera worker failed for %s.", self.camera.id)
                self._set_status("error", str(error))
                self.recorder.abort()
            finally:
                capture.release()
            if not self.stop_event.is_set():
                self.stop_event.wait(1)
        self._set_status("stopped")
        LOGGER.info("Camera capture stopped camera_id=%s", self.camera.id)


class CameraService:
    def __init__(self, settings: Settings, database: EventDatabase):
        self.settings = settings
        self.database = database
        self.notifications: EmailNotificationService | None = None
        self.started = False
        if not settings.cameras:
            LOGGER.warning("No cameras configured; add a camera from the configuration page.")
            self.detector = None
            self.finalizer = None
            self.workers = {}
            return
        if shutil.which(settings.ffmpeg_path) is None:
            raise RuntimeError(f"FFmpeg executable not found: {settings.ffmpeg_path}")
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
        video_encoder = resolve_h264_encoder(settings.ffmpeg_path)
        self.detector = ObjectDetector(settings.model_path, settings.yolo_confidence)
        self.finalizer = ClipFinalizer()
        notifications = EmailNotificationService(database)
        self.notifications = notifications
        self.workers = {
            camera.id: CameraWorker(
                camera, settings, database, self.detector, self.finalizer, video_encoder,
                notifications,
            )
            for camera in settings.cameras
        }

    def start(self) -> None:
        if self.started:
            return
        for worker in self.workers.values():
            worker.start()
        self.started = True

    def stop(self) -> None:
        for worker in self.workers.values():
            worker.stop()
        if self.finalizer is not None:
            self.finalizer.shutdown()
        if self.notifications is not None:
            self.notifications.close()
        self.started = False

    def camera_list(self) -> list[dict[str, str | None]]:
        return [
            {
                "id": camera.id,
                "name": camera.name,
                "state": self.workers[camera.id].get_status()["state"],
                "last_error": self.workers[camera.id].get_status()["last_error"],
            }
            for camera in self.settings.cameras
        ]
