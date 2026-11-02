import logging
import threading
from dataclasses import dataclass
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
        self.device = self._select_device()

    def detect(self, frame: np.ndarray) -> list[Detection]:
        with self.inference_lock:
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
                results = self.model.predict(
                    frame, device=self.device, conf=self.confidence, imgsz=640,
                    half=False, verbose=False,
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

    @staticmethod
    def _select_device() -> str:
        if not torch.cuda.is_available():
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
            return "cpu"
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
