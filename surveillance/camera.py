import logging
import os
import shutil
import threading
import time
from collections import deque

import cv2

from surveillance import gpu_frames
from surveillance.annotation import ClipAnnotator, output_width_from_env
from surveillance.capture_policy import CameraCaptureSettings, FrameTransformer
from surveillance.snapshots import SnapshotArchiver
from surveillance.config import CameraConfig, Settings
from surveillance.database import EventDatabase
from surveillance.detection import (
    Detection, MotionDetector, ObjectDetector, annotate, scale_detections,
)
from surveillance.frame_source import (
    FFmpegFrameSource, FramePair, FrameSourceError, GstFrameSource, cuda_decoding_available,
    nvdec_available,
)
from surveillance.notifications import EmailNotificationService
from surveillance.recorder import ClipFinalizer, EventRecorder, FrameSample
from surveillance.segments import SegmentBuffer
from surveillance.stationary import StationaryVehicles

LOGGER = logging.getLogger(__name__)
SCHEDULE_CHECK_SECONDS = 15
# After hardware decoding fails to produce a frame while CPU decoding works, keep using the
# CPU for this long before trying the hardware again (for example after a driver upgrade).
HARDWARE_RETRY_SECONDS = 600
# The live picture (JPEG with detection boxes) is only made while someone asked for it
# within this many seconds: encoding 4K frames costs far more than anything else per frame.
LIVE_VIEW_IDLE_SECONDS = 5.0
# A ready-made live JPEG older than this is not the current frame; encode one instead.
HARDWARE_JPEG_MAX_AGE = 0.5
# How long a request for the live picture waits for the first one after an idle spell.
FRESH_FRAME_WAIT_SECONDS = 2.0


def choose_hardware_decoder(ffmpeg_path: str) -> str | None:
    """The hardware decoder to try first: ``nvdec`` (Jetson), ``cuda`` (FFmpeg), or None.

    ``CAMERA_HW_DECODE=cpu`` keeps decoding on the CPU even when hardware is available.
    """
    if os.getenv("CAMERA_HW_DECODE", "auto").strip().lower() == "cpu":
        return None
    if nvdec_available():
        return "nvdec"
    if cuda_decoding_available(ffmpeg_path):
        return "cuda"
    return None


class _CorrectedFrame:
    """A frame pair's full-resolution picture with rotation/straightening applied, made on first use."""

    def __init__(self, pair: FramePair, transformer: FrameTransformer, settings: CameraCaptureSettings):
        self.pair = pair
        self.transformer = transformer
        self.settings = settings
        self._frame = None
        width, height = pair.full_size
        self.size = (height, width) if settings.rotation in (90, 270) else (width, height)

    def get(self):
        if self._frame is None:
            frame = self.pair.full()
            if self.settings.transforms_image:
                frame = self.transformer.apply(frame, self.settings)
            self._frame = frame
        return self._frame


class CameraWorker:
    def __init__(
        self,
        camera: CameraConfig,
        settings: Settings,
        database: EventDatabase,
        detector: ObjectDetector,
        finalizer: ClipFinalizer,
        notifications: EmailNotificationService,
        snapshots: SnapshotArchiver | None = None,
        annotator: ClipAnnotator | None = None,
    ):
        self.camera = camera
        self.snapshots = snapshots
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
        self.capture_settings = CameraCaptureSettings.from_dict(
            database.load_configuration().get("camera_capture_settings", {}).get(camera.id)
        )
        self.transformer = FrameTransformer(use_gpu=True)
        self.analysis_transformer = FrameTransformer()
        self.hardware_decoder = choose_hardware_decoder(settings.ffmpeg_path)
        self._hardware_failed_at: float | None = None
        self._source: FFmpegFrameSource | None = None
        self._source_lock = threading.Lock()
        self.recording_active = True
        self.motion_active = True
        self._schedule_checked = 0.0
        self.motion = MotionDetector(settings.motion_threshold)
        # Parked vehicles neither raise alerts nor start or extend recordings.
        self.stationary = StationaryVehicles(camera.id)
        # Recordings are cut from a stream-copied buffer of the camera's own video.
        self.segments = SegmentBuffer(
            camera.id, camera.rtsp_url, settings.ffmpeg_path,
            settings.storage_dir / ".tmp" / "segments" / camera.id, settings.audio_enabled,
        )
        self.recorder = EventRecorder(
            camera, settings, database, finalizer.executor, self.segments,
            annotator.notify if annotator is not None and annotator.enabled else None,
        )
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"camera-{camera.id}")
        self.frame_lock = threading.Lock()
        self.frame_ready = threading.Condition(self.frame_lock)
        # Made only while someone is watching (see LIVE_VIEW_IDLE_SECONDS); None otherwise.
        self.latest_jpeg: bytes | None = None
        # The most recent frame before rotation/straightening, for orientation previews.
        self.latest_raw_frame = None
        self._viewer_seen = float("-inf")
        self.status_lock = threading.Lock()
        self.status = {"state": "starting", "last_error": None, "last_frame": None, "decoder": None}

    def start(self) -> None:
        LOGGER.info("Starting camera worker camera_id=%s", self.camera.id)
        # Apply the schedule first so the video buffer does not connect when it is off.
        self._refresh_schedule(time.monotonic())
        self.segments.start()
        self.thread.start()

    def stop(self) -> None:
        LOGGER.info("Stopping camera worker camera_id=%s", self.camera.id)
        self.stop_event.set()
        with self._source_lock:
            source = self._source
        if source is not None:
            source.close()  # unblocks a capture thread waiting on the stream
        if self.thread.is_alive():
            self.thread.join(timeout=5)
        self.recorder.abort()
        self.segments.stop()

    def get_frame(self) -> bytes | None:
        """The live picture as JPEG; asking for it keeps it being made for a few seconds."""
        return self._wait_for_frame("latest_jpeg")

    def get_raw_frame(self):
        """Return the latest captured frame as it came from the camera (not rotated)."""
        return self._wait_for_frame("latest_raw_frame")

    def viewing(self, now: float | None = None) -> bool:
        """Whether someone asked for the live picture recently."""
        return (time.monotonic() if now is None else now) - self._viewer_seen < LIVE_VIEW_IDLE_SECONDS

    def _wait_for_frame(self, attribute: str):
        self._viewer_seen = time.monotonic()
        with self.frame_ready:
            if getattr(self, attribute) is None and self.get_status().get("state") == "connected":
                # The capture loop starts making pictures again at its next frame.
                self.frame_ready.wait_for(
                    lambda: getattr(self, attribute) is not None, FRESH_FRAME_WAIT_SECONDS,
                )
            return getattr(self, attribute)

    def get_status(self) -> dict[str, str | None]:
        with self.status_lock:
            return dict(self.status)

    def update_capture_settings(self, settings: CameraCaptureSettings) -> None:
        """Swap in new rotation/schedule settings; the capture loop picks them up next frame."""
        self.capture_settings = settings
        self._schedule_checked = 0.0

    def _refresh_schedule(self, now: float) -> None:
        if now - self._schedule_checked < SCHEDULE_CHECK_SECONDS:
            return
        self._schedule_checked = now
        settings = self.capture_settings
        recording_active = settings.recording.is_active()
        motion_active = settings.motion.is_active()
        if recording_active != self.recording_active or motion_active != self.motion_active:
            LOGGER.info(
                "Camera capture schedule changed camera_id=%s recording=%s motion_detection=%s",
                self.camera.id,
                "on" if recording_active else "off",
                "on" if motion_active else "off",
            )
        self.recording_active = recording_active
        self.motion_active = motion_active
        # Clips need both, so the stream copy (an extra RTSP session) only runs then.
        self.segments.set_enabled(recording_active and motion_active)

    def _set_status(self, state: str, error: str | None = None) -> None:
        with self.status_lock:
            self.status.update(state=state, last_error=error)

    def _choose_hardware(self, now: float) -> bool:
        if not self.hardware_decoder:
            return False
        return (
            self._hardware_failed_at is None
            or now - self._hardware_failed_at >= HARDWARE_RETRY_SECONDS
        )

    def _new_source(self, use_hardware: bool):
        url, fps = self.camera.rtsp_url, self.settings.capture_fps
        if use_hardware and self.hardware_decoder == "nvdec":
            return GstFrameSource(url, fps)
        return FFmpegFrameSource(
            self.settings.ffmpeg_path, url, fps, use_hardware and self.hardware_decoder == "cuda",
        )

    def _open_source(self) -> tuple[FFmpegFrameSource | GstFrameSource, FramePair] | None:
        """Start a decoder and return it with its first frame pair, or None to try again."""
        use_hardware = self._choose_hardware(time.monotonic())
        LOGGER.info(
            "Opening RTSP capture camera_id=%s decoder=%s",
            self.camera.id, self.hardware_decoder if use_hardware else "cpu",
        )
        source = self._new_source(use_hardware)
        with self._source_lock:
            if self.stop_event.is_set():
                return None
            self._source = source
        try:
            source.open()
            first = source.read()
        except (OSError, ValueError, FrameSourceError) as error:
            message = str(error)
            first = None
        else:
            message = source.last_error()
        if first is not None:
            if use_hardware:
                self._hardware_failed_at = None
            return source, first
        source.close()
        if self.stop_event.is_set():
            return None
        if use_hardware:
            # Retry on the CPU straight away; if that works too, the hardware is the problem.
            LOGGER.warning(
                "Hardware decoding (%s) produced no frames camera_id=%s; retrying with CPU decoding: %s",
                self.hardware_decoder, self.camera.id, message,
            )
            self._hardware_failed_at = time.monotonic()
        else:
            if self.hardware_decoder:
                # Neither decoder got a frame: the camera, not the hardware, is unreachable.
                self._hardware_failed_at = None
            LOGGER.warning("Unable to open RTSP capture camera_id=%s; retrying: %s", self.camera.id, message)
            self._set_status("disconnected", f"Unable to open the RTSP stream. {message}".strip())
            self.stop_event.wait(3)
        return None

    def _encode_jpeg(self, image) -> bytes | None:
        jpeg_bytes = gpu_frames.encode_jpeg(image, 75)
        if jpeg_bytes is None:
            encoded, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 75])
            jpeg_bytes = jpeg.tobytes() if encoded else None
        return jpeg_bytes

    def _run(self) -> None:
        # The decoder already delivers frames at the capture rate; this only drops bursts of
        # frames that arrive together (for example, buffered frames after a reconnect).
        #
        # Each step below converts or transforms a frame only when something needs it: the
        # analysis frame while motion detection is on, the full frame for the live picture,
        # a due snapshot, or an alert or clip thumbnail. A camera nobody watches, with motion
        # detection off, costs little more than reading its frames from the decoder.
        # Hardware decoding hands over frames picked from the camera's own rate (for example
        # every second frame of 15 fps), so normal gaps can be well under 1/fps.
        min_gap = 0.35 / self.settings.capture_fps
        while not self.stop_event.is_set():
            opened = self._open_source()
            if opened is None:
                continue
            source, frames = opened
            self._set_status("connected")
            with self.status_lock:
                self.status["decoder"] = source.decoder
            width, height = source.resolution
            LOGGER.info(
                "RTSP capture connected camera_id=%s resolution=%sx%s decoder=%s capture_fps=%.2f",
                self.camera.id, width, height, source.decoder, self.settings.capture_fps,
            )
            last_inference = 0.0
            last_detections: list[Detection] = []
            # last_detections without parked vehicles: what alerts and recordings act on.
            last_active_detections: list[Detection] = []
            last_moving_detections: list[Detection] = []
            last_sample = 0.0
            last_health_log = time.monotonic()
            sampled_frames = 0
            buffer: deque[FrameSample] = deque()
            applied_transform = None
            try:
                while not self.stop_event.is_set():
                    if frames is None:
                        frames = source.read()
                    if frames is None:
                        if self.stop_event.is_set():
                            break
                        error = source.last_error()
                        LOGGER.warning(
                            "RTSP capture stopped returning frames camera_id=%s: %s", self.camera.id, error,
                        )
                        self._set_status("reconnecting", error)
                        break
                    pair, frames = frames, None
                    now = time.monotonic()
                    if now - last_sample < min_gap:
                        continue
                    last_sample = now
                    sampled_frames += 1
                    captured_wall_time = time.time()
                    settings = self.capture_settings
                    transform = (settings.rotation, settings.straighten)
                    if transform != applied_transform:
                        if applied_transform is not None:
                            # The frame geometry changed: close the clip and relearn the background.
                            LOGGER.info(
                                "Camera image orientation changed camera_id=%s rotation=%s straighten=%s",
                                self.camera.id, settings.rotation, settings.straighten,
                            )
                            if self.recorder.active:
                                self.recorder.finish(now)
                            buffer.clear()
                            self.motion = MotionDetector(self.settings.motion_threshold)
                            self.stationary.reset()
                            last_detections, last_active_detections, last_moving_detections = [], [], []
                        applied_transform = transform
                        self.recorder.rotation = settings.rotation
                    full = _CorrectedFrame(pair, self.transformer, settings)
                    full_width, full_height = full.size
                    viewing = self.viewing(now)
                    hardware_jpeg = viewing and not settings.transforms_image
                    source.set_jpeg(hardware_jpeg)
                    with self.frame_ready:
                        self.latest_raw_frame = pair.full() if viewing else None
                        if not viewing:
                            self.latest_jpeg = None  # never serve a stale picture later
                    if self.snapshots is not None and self.snapshots.is_due(self.camera.id, captured_wall_time):
                        # The corrected frame, before detection boxes are drawn on it.
                        self.snapshots.maybe_capture(self.camera.id, full.get(), captured_wall_time)
                    self._refresh_schedule(now)
                    if not self.recording_active and self.recorder.active:
                        self.recorder.finish(now)
                        buffer.clear()
                    if self.motion_active:
                        # Motion and object detection run on the smaller analysis frame;
                        # boxes are mapped back onto the full-resolution frame.
                        analysis_frame = pair.analysis()
                        if settings.transforms_image:
                            analysis_frame = self.analysis_transformer.apply(analysis_frame, settings)
                        motion = self.motion.has_motion(analysis_frame)
                    else:
                        motion = False
                        last_detections, last_active_detections, last_moving_detections = [], [], []
                    if self.motion_active and (motion or self.recorder.active) and now - last_inference >= self.settings.inference_interval:
                        last_detections = scale_detections(
                            self.detector.detect(analysis_frame),
                            full_width / analysis_frame.shape[1],
                            full_height / analysis_frame.shape[0],
                        )
                        last_inference = now
                        last_active_detections = self.stationary.filter(last_detections, now)
                        last_moving_detections = self.notifications.observe_detections(
                            self.camera.id,
                            self.camera.name,
                            last_active_detections,
                            full_width,
                            full_height,
                            full.get,  # made only if an alert needs a thumbnail
                            time.strftime(
                                "%Y-%m-%dT%H:%M:%SZ",
                                time.gmtime(captured_wall_time),
                            ),
                        )
                    detections_are_current = (
                        (self.recorder.active or motion)
                        and now - last_inference < self.settings.inference_interval * 1.5
                    )
                    # The live view still boxes parked vehicles; recordings ignore them.
                    detections = last_detections if detections_are_current else []
                    active_detections = last_active_detections if detections_are_current else []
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
                        detection for detection in active_detections
                        if self.record_animal or detection.category != "animal"
                    ]
                    jpeg_bytes = None
                    if viewing:
                        # A frame with no boxes to draw comes ready-encoded from the hardware
                        # JPEG engine, when the decoder offers one and the picture needs no
                        # rotation or straightening; otherwise it is encoded here.
                        if hardware_jpeg and not detections:
                            jpeg_bytes = source.latest_jpeg(HARDWARE_JPEG_MAX_AGE)
                        if jpeg_bytes is None:
                            jpeg_bytes = self._encode_jpeg(
                                annotate(full.get(), detections) if detections else full.get()
                            )
                        if jpeg_bytes is not None:
                            with self.frame_ready:
                                self.latest_jpeg = jpeg_bytes
                                self.frame_ready.notify_all()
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
                        if moving_recording_detections and self.recording_active:
                            if sample.jpeg is None:
                                # The clip's thumbnail: this frame with its detection boxes.
                                sample.jpeg = self._encode_jpeg(
                                    annotate(full.get(), detections) if detections else full.get()
                                ) or b""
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
                source.close()
                with self._source_lock:
                    self._source = None
            if not self.stop_event.is_set():
                self.stop_event.wait(1)
        self._set_status("stopped")
        LOGGER.info("Camera capture stopped camera_id=%s", self.camera.id)


class CameraService:
    def __init__(self, settings: Settings, database: EventDatabase):
        self.settings = settings
        self.database = database
        self.notifications: EmailNotificationService | None = None
        self.snapshots: SnapshotArchiver | None = None
        self.annotator: ClipAnnotator | None = None
        self.started = False
        self.started_at = time.time()
        if not settings.cameras:
            LOGGER.warning("No cameras configured; add a camera from the configuration page.")
            self.detector = None
            self.finalizer = None
            self.workers = {}
            return
        if shutil.which(settings.ffmpeg_path) is None:
            raise RuntimeError(f"FFmpeg executable not found: {settings.ffmpeg_path}")
        self.detector = ObjectDetector(settings.model_path, settings.yolo_confidence)
        self.finalizer = ClipFinalizer()
        notifications = EmailNotificationService(database)
        self.notifications = notifications
        self.snapshots = SnapshotArchiver(settings.storage_dir, database.load_snapshot_settings())
        self.annotator = ClipAnnotator(
            database, self.detector, settings.storage_dir, settings.ffmpeg_path, output_width_from_env(),
        )
        self.workers = {
            camera.id: CameraWorker(
                camera, settings, database, self.detector, self.finalizer,
                notifications, self.snapshots, self.annotator,
            )
            for camera in settings.cameras
        }

    def start(self) -> None:
        if self.started:
            return
        for worker in self.workers.values():
            worker.start()
        if self.annotator is not None:
            self.annotator.start()
        self.started = True

    def stop(self) -> None:
        for worker in self.workers.values():
            worker.stop()
        if self.finalizer is not None:
            self.finalizer.shutdown()
        if self.annotator is not None:
            self.annotator.stop()
        if self.notifications is not None:
            self.notifications.close()
        if self.snapshots is not None:
            self.snapshots.shutdown()
        self.started = False

    def reload_snapshot_settings(self) -> None:
        if self.snapshots is not None:
            self.snapshots.update_settings(self.database.load_snapshot_settings())

    def reload_capture_settings(self) -> None:
        stored = self.database.load_configuration().get("camera_capture_settings", {})
        for camera_id, worker in self.workers.items():
            worker.update_capture_settings(CameraCaptureSettings.from_dict(stored.get(camera_id)))

    def camera_list(self) -> list[dict[str, str | bool | None]]:
        cameras = []
        for camera in self.settings.cameras:
            worker = self.workers[camera.id]
            status = worker.get_status()
            cameras.append({
                "id": camera.id,
                "name": camera.name,
                "state": status["state"],
                "last_error": status["last_error"],
                "recording_active": worker.recording_active,
                "motion_active": worker.motion_active,
            })
        return cameras
