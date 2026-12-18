import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import torch
from ultralytics import YOLO

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Detection:
    label: str
    category: str
    confidence: float
    box: tuple[int, int, int, int]


def scale_detections(detections: list[Detection], scale_x: float, scale_y: float) -> list[Detection]:
    """Map boxes found on a downscaled analysis frame onto the full-resolution frame."""
    if scale_x == 1 and scale_y == 1:
        return detections
    return [
        Detection(
            detection.label, detection.category, detection.confidence,
            (
                round(detection.box[0] * scale_x), round(detection.box[1] * scale_y),
                round(detection.box[2] * scale_x), round(detection.box[3] * scale_y),
            ),
        )
        for detection in detections
    ]


class MotionDetector:
    def __init__(self, threshold: float):
        self.threshold = threshold
        self.background = cv2.createBackgroundSubtractorMOG2(
            history=400, varThreshold=32, detectShadows=False
        )

    def has_motion(self, frame: np.ndarray) -> bool:
        height, width = frame.shape[:2]
        sample = cv2.resize(frame, (min(640, width), max(1, int(height * min(640, width) / width))))
        gray = cv2.cvtColor(sample, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        mask = self.background.apply(gray)
        _, mask = cv2.threshold(mask, 200, 255, cv2.THRESH_BINARY)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        return cv2.countNonZero(mask) / mask.size >= self.threshold


class ObjectDetector:
    VEHICLES = {"bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat"}
    ANIMALS = {
        "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear",
        "zebra", "giraffe", "raccoon", "fox", "squirrel", "rabbit", "hare",
        "opossum", "possum", "skunk", "otter", "beaver", "deer", "moose",
        "elk", "coyote", "wolf", "lion", "tiger", "leopard", "cheetah",
        "monkey", "ape", "gorilla", "chimpanzee", "kangaroo", "koala",
        "panda", "bat", "mouse", "rat", "hamster", "hedgehog", "ferret",
        "weasel", "badger", "boar", "pig", "goat", "llama", "alpaca",
        "camel", "turtle", "snake", "lizard", "frog", "alligator",
        "crocodile",
    }

    def __init__(self, model_path: str, confidence: float = 0.75):
        self.model = YOLO(model_path)
        self.confidence = confidence
        self.inference_lock = threading.Lock()
        # Why inference runs on the CPU, when it does; None while a GPU is used.
        self.cpu_reason: str | None = None
        self.gpu_name: str | None = None
        self.inference_count = 0
        self.last_inference_at: float | None = None
        self.average_inference_ms: float | None = None
        self.device = self._select_device()
        self.model_path = model_path
        if model_path.endswith(".engine"):
            self._load_engine_or_fallback(model_path)
        LOGGER.info(
            "Object detection device=%s model=%s%s",
            self.device,
            self.model_path,
            f" gpu={self.gpu_name}" if self.gpu_name else f" reason={self.cpu_reason}",
        )

    def _load_engine_or_fallback(self, engine_path: str) -> None:
        """Warm up a TensorRT engine now; fall back to the matching .pt model if it cannot run.

        Ultralytics only loads an engine on the first prediction, so without this a broken
        engine (e.g. built for another TensorRT version or GPU) would fail every detection.
        """
        try:
            if not self.using_gpu:
                raise RuntimeError("TensorRT engines need a CUDA GPU")
            self.model.predict(
                np.zeros((640, 640, 3), dtype=np.uint8), device=self.device,
                imgsz=640, half=True, verbose=False,
            )
        except Exception as error:
            fallback = str(Path(engine_path).with_suffix(".pt"))
            LOGGER.warning(
                "TensorRT engine %s could not be used, falling back to %s: %s",
                engine_path, fallback, error,
            )
            self.model = YOLO(fallback)
            self.model_path = fallback

    @property
    def using_gpu(self) -> bool:
        return self.device.startswith("cuda")

    def status(self) -> dict[str, Any]:
        """A snapshot of which device runs detection, and why, for health reporting."""
        return {
            "device": self.device,
            "using_gpu": self.using_gpu,
            "gpu_name": self.gpu_name if self.using_gpu else None,
            "cpu_reason": None if self.using_gpu else self.cpu_reason,
            "inference_count": self.inference_count,
            "last_inference_at": self.last_inference_at,
            "average_inference_ms": (
                round(self.average_inference_ms, 1) if self.average_inference_ms is not None else None
            ),
        }

    def detect(self, frame: np.ndarray) -> list[Detection]:
        with self.inference_lock:
            started = time.perf_counter()
            try:
                results: Any = self.model.predict(
                    frame,
                    device=self.device,
                    conf=self.confidence,
                    imgsz=640,
                    half=self.device.startswith("cuda"),
                    verbose=False,
                )
            except Exception as error:
                if self.device == "cpu" or "no kernel image is available" not in str(error).lower():
                    raise
                LOGGER.warning(
                    "CUDA inference is unsupported by this GPU/PyTorch build; "
                    "retrying on CPU: %s",
                    error,
                )
                self.device = "cpu"
                self.cpu_reason = f"CUDA inference failed at runtime, so detection fell back to the CPU: {error}"
                results = self.model.predict(
                    frame, device=self.device, conf=self.confidence, imgsz=640,
                    half=False, verbose=False,
                )
            elapsed_ms = (time.perf_counter() - started) * 1000
            self.inference_count += 1
            self.last_inference_at = time.time()
            self.average_inference_ms = (
                elapsed_ms if self.average_inference_ms is None
                else self.average_inference_ms * 0.9 + elapsed_ms * 0.1
            )
        detections = []
        for result in results:
            names = result.names
            for box in result.boxes:
                class_id = int(box.cls.item())
                label = str(names[class_id]).lower()
                if label == "person":
                    category = "person"
                elif label in self.VEHICLES:
                    category = "vehicle"
                elif label in self.ANIMALS:
                    category = "animal"
                else:
                    continue
                coordinates = tuple(int(value) for value in box.xyxy[0].tolist())
                detections.append(
                    Detection(label, category, float(box.conf.item()), coordinates)
                )
        return detections

    def _select_device(self) -> str:
        if not torch.cuda.is_available():
            if torch.version.cuda is None:
                self.cpu_reason = "This PyTorch build has no CUDA support."
            elif torch.cuda.device_count() == 0:
                self.cpu_reason = (
                    "PyTorch cannot reach an NVIDIA GPU. The driver may be missing, or a "
                    "driver upgrade may need a reboot (check GPU driver status)."
                )
            else:
                self.cpu_reason = "CUDA is not available to PyTorch."
            LOGGER.warning("Object detection is using the CPU: %s", self.cpu_reason)
            return "cpu"
        device_index = torch.cuda.current_device()
        capability = torch.cuda.get_device_capability(device_index)
        architectures = torch.cuda.get_arch_list()
        if not ObjectDetector._supports_capability(capability, architectures):
            LOGGER.warning(
                "GPU %s has compute capability sm_%s%s, which is not supported by "
                "this PyTorch build (architectures: %s); using CPU inference.",
                torch.cuda.get_device_name(device_index),
                capability[0],
                capability[1],
                ", ".join(architectures),
            )
            self.cpu_reason = (
                f"GPU {torch.cuda.get_device_name(device_index)} (sm_{capability[0]}{capability[1]}) "
                "is not supported by this PyTorch build."
            )
            return "cpu"
        self.gpu_name = torch.cuda.get_device_name(device_index)
        return f"cuda:{device_index}"

    @staticmethod
    def _supports_capability(
        capability: tuple[int, int], architectures: list[str]
    ) -> bool:
        major, minor = capability
        for architecture in architectures:
            if not architecture.startswith("sm_"):
                continue
            number = architecture[3:]
            if not number.isdigit():
                continue
            compiled_major, compiled_minor = divmod(int(number), 10)
            if compiled_major == major and compiled_minor <= minor:
                return True
        return False


def annotate(frame: np.ndarray, detections: list[Detection]) -> np.ndarray:
    output = frame.copy()
    colors = {"person": (48, 190, 96), "vehicle": (40, 150, 240), "animal": (220, 100, 210)}
    for detection in detections:
        x1, y1, x2, y2 = detection.box
        color = colors[detection.category]
        cv2.rectangle(output, (x1, y1), (x2, y2), color, max(2, output.shape[1] // 1200))
        text = f"{detection.label} {detection.confidence:.0%}"
        cv2.putText(
            output, text, (x1, max(24, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX,
            max(0.6, output.shape[1] / 1800), color, 2, cv2.LINE_AA,
        )
    return output
