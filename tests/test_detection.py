import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch

from surveillance.detection import ObjectDetector


class FakeModel:
    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = []

    def predict(self, frame, **kwargs):
        self.calls.append(kwargs)
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return []


class FakeBox:
    def __init__(self, class_id, confidence=0.9):
        self.cls = SimpleNamespace(item=lambda: class_id)
        self.xyxy = [SimpleNamespace(tolist=lambda: [10, 20, 30, 40])]
        self.conf = SimpleNamespace(item=lambda: confidence)


class ObjectDetectorTests(unittest.TestCase):
    def make_detector(self, model, cuda_available=False, archs=None):
        with (
            patch("surveillance.detection.YOLO", return_value=model),
            patch("surveillance.detection.torch.cuda.is_available", return_value=cuda_available),
            patch("surveillance.detection.torch.cuda.current_device", return_value=0),
            patch("surveillance.detection.torch.cuda.get_device_capability", return_value=(7, 5)),
            patch("surveillance.detection.torch.cuda.get_arch_list", return_value=archs or []),
            patch("surveillance.detection.torch.cuda.get_device_name", return_value="Test GPU"),
        ):
            return ObjectDetector("test-model.pt")

    def make_engine_detector(self, models, cuda_available=True):
        with (
            patch("surveillance.detection.YOLO", side_effect=models) as yolo,
            patch("surveillance.detection.torch.cuda.is_available", return_value=cuda_available),
            patch("surveillance.detection.torch.cuda.current_device", return_value=0),
            patch("surveillance.detection.torch.cuda.get_device_capability", return_value=(8, 7)),
            patch("surveillance.detection.torch.cuda.get_arch_list", return_value=["sm_87"]),
            patch("surveillance.detection.torch.cuda.get_device_name", return_value="Orin"),
        ):
            return ObjectDetector("models/yolov8n.engine"), yolo

    def test_working_tensorrt_engine_is_warmed_up_and_kept(self):
        engine = FakeModel()
        detector, yolo = self.make_engine_detector([engine])

        self.assertIs(detector.model, engine)
        self.assertEqual(detector.model_path, "models/yolov8n.engine")
        self.assertEqual(len(engine.calls), 1)
        self.assertEqual(engine.calls[0]["device"], "cuda:0")
        yolo.assert_called_once_with("models/yolov8n.engine")

    def test_unusable_tensorrt_engine_falls_back_to_pt_model(self):
        engine = FakeModel(RuntimeError("engine plan built for another TensorRT version"))
        fallback = FakeModel()
        with self.assertLogs("surveillance.detection", level="WARNING"):
            detector, yolo = self.make_engine_detector([engine, fallback])

        self.assertIs(detector.model, fallback)
        self.assertEqual(detector.model_path, "models/yolov8n.pt")
        self.assertEqual(yolo.call_args_list[-1].args, ("models/yolov8n.pt",))
        self.assertEqual(detector.detect(np.zeros((32, 32, 3), dtype=np.uint8)), [])

    def test_selects_cpu_when_gpu_architecture_is_not_in_torch_build(self):
        model = FakeModel()
        with patch("surveillance.detection.YOLO", return_value=model), patch(
            "surveillance.detection.torch.cuda.is_available", return_value=True
        ), patch("surveillance.detection.torch.cuda.current_device", return_value=0), patch(
            "surveillance.detection.torch.cuda.get_device_capability", return_value=(6, 1)
        ), patch(
            "surveillance.detection.torch.cuda.get_arch_list", return_value=["sm_75", "sm_80"]
        ), patch(
            "surveillance.detection.torch.cuda.get_device_name", return_value="GTX 1070"
        ):
            detector = ObjectDetector("test-model.pt")

        self.assertEqual(detector.device, "cpu")
        self.assertEqual(detector.detect(np.zeros((32, 32, 3), dtype=np.uint8)), [])
        self.assertEqual(model.calls[0]["device"], "cpu")

    def test_selects_cuda_when_build_has_compatible_lower_minor_architecture(self):
        model = FakeModel()
        with patch("surveillance.detection.YOLO", return_value=model), patch(
            "surveillance.detection.torch.cuda.is_available", return_value=True
        ), patch("surveillance.detection.torch.cuda.current_device", return_value=0), patch(
            "surveillance.detection.torch.cuda.get_device_capability", return_value=(6, 1)
        ), patch(
            "surveillance.detection.torch.cuda.get_arch_list", return_value=["sm_50", "sm_60", "sm_70"]
        ), patch(
            "surveillance.detection.torch.cuda.get_device_name", return_value="GTX 1070"
        ):
            detector = ObjectDetector("test-model.pt")

        self.assertEqual(detector.device, "cuda:0")
        self.assertEqual(detector.detect(np.zeros((32, 32, 3), dtype=np.uint8)), [])
        self.assertEqual(model.calls[0]["device"], "cuda:0")
        self.assertEqual(model.calls[0]["conf"], 0.75)
        self.assertEqual(model.calls[0]["imgsz"], 640)
        self.assertTrue(model.calls[0]["half"])

    def test_retries_on_cpu_when_cuda_kernel_is_unavailable(self):
        model = FakeModel(
            torch.AcceleratorError(
                "CUDA error: no kernel image is available for execution on the device"
            )
        )
        detector = self.make_detector(model, cuda_available=True, archs=["sm_75"])

        self.assertEqual(detector.detect(np.zeros((32, 32, 3), dtype=np.uint8)), [])
        self.assertEqual([call["device"] for call in model.calls], ["cuda:0", "cpu"])
        self.assertFalse(model.calls[1]["half"])
        self.assertEqual(detector.device, "cpu")

    def test_status_reports_gpu_name_when_using_cuda(self):
        detector = self.make_detector(FakeModel(), cuda_available=True, archs=["sm_75"])
        status = detector.status()
        self.assertTrue(status["using_gpu"])
        self.assertEqual(status["gpu_name"], "Test GPU")
        self.assertIsNone(status["cpu_reason"])

    def test_status_explains_cpu_when_cuda_is_unavailable(self):
        with patch("surveillance.detection.torch.cuda.device_count", return_value=0), \
                patch("surveillance.detection.torch.version.cuda", "12.1"):
            detector = self.make_detector(FakeModel(), cuda_available=False)
        status = detector.status()
        self.assertFalse(status["using_gpu"])
        self.assertIn("reboot", status["cpu_reason"])

    def test_status_explains_runtime_cpu_fallback_and_counts_inferences(self):
        model = FakeModel(
            torch.AcceleratorError("CUDA error: no kernel image is available for execution on the device")
        )
        detector = self.make_detector(model, cuda_available=True, archs=["sm_75"])
        detector.detect(np.zeros((32, 32, 3), dtype=np.uint8))
        status = detector.status()
        self.assertFalse(status["using_gpu"])
        self.assertIn("fell back to the CPU", status["cpu_reason"])
        self.assertEqual(status["inference_count"], 1)
        self.assertIsNotNone(status["average_inference_ms"])

    def test_propagates_unrelated_inference_errors(self):
        model = FakeModel(RuntimeError("model weights are invalid"))
        detector = self.make_detector(model, cuda_available=True, archs=["sm_75"])

        with self.assertRaisesRegex(RuntimeError, "model weights are invalid"):
            detector.detect(np.zeros((32, 32, 3), dtype=np.uint8))

    def test_classifies_custom_raccoon_model_output_as_an_animal(self):
        result = SimpleNamespace(
            names={0: "raccoon"},
            boxes=[FakeBox(0)],
        )
        model = FakeModel()
        model.predict = lambda frame, **kwargs: [result]
        detector = self.make_detector(model)

        detections = detector.detect(np.zeros((32, 32, 3), dtype=np.uint8))

        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0].label, "raccoon")
        self.assertEqual(detections[0].category, "animal")


if __name__ == "__main__":
    unittest.main()
