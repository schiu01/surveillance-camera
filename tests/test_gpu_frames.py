import os
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from surveillance import gpu_frames
from surveillance.capture_policy import CameraCaptureSettings, FrameTransformer, straighten_matrix


def reset_gpu_state():
    gpu_frames._state.update(checked=False, enabled=False, reason=None)
    gpu_frames._grids.clear()


def sample_frame(width=320, height=180):
    rng = np.random.default_rng(7)
    frame = cv2.resize(rng.integers(0, 256, (18, 32, 3), dtype=np.uint8), (width, height))
    cv2.rectangle(frame, (40, 30), (200, 120), (10, 200, 60), -1)
    return frame


class GpuFramesTests(unittest.TestCase):
    def setUp(self):
        reset_gpu_state()
        self.addCleanup(reset_gpu_state)

    def test_frame_gpu_cpu_setting_disables_gpu_paths(self):
        with patch.dict(os.environ, {"FRAME_GPU": "cpu"}):
            self.assertFalse(gpu_frames.enabled())
            self.assertIsNone(gpu_frames.encode_jpeg(sample_frame(), 75))
            self.assertIsNone(gpu_frames.warp_affine(sample_frame(), np.eye(2, 3)))

    def test_runtime_failure_disables_gpu_and_transformer_falls_back_to_cpu(self):
        gpu_frames._state.update(checked=True, enabled=True)
        frame = sample_frame()
        settings = CameraCaptureSettings(straighten=12.0)
        with patch.object(gpu_frames, "_grid_for", side_effect=RuntimeError("CUDA error")):
            with self.assertLogs("surveillance.gpu_frames", level="WARNING"):
                result = FrameTransformer(use_gpu=True).apply(frame, settings)

        expected = cv2.warpAffine(
            frame, straighten_matrix(320, 180, 12.0), (320, 180),
            flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0),
        )
        np.testing.assert_array_equal(result, expected)
        self.assertFalse(gpu_frames.enabled())

    def test_gpu_results_match_opencv_when_cuda_is_available(self):
        with patch.dict(os.environ, {"FRAME_GPU": "auto"}):
            if not gpu_frames.enabled():
                self.skipTest(f"GPU frame processing unavailable: {gpu_frames._state['reason']}")
            frame = sample_frame()
            matrix = straighten_matrix(320, 180, 33.5)
            warped = gpu_frames.warp_affine(frame, matrix)
            expected = cv2.warpAffine(
                frame, matrix, (320, 180), flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0),
            )
            self.assertEqual(warped.shape, expected.shape)
            difference = np.abs(warped.astype(int) - expected.astype(int))
            self.assertLess(difference.mean(), 2.0)

            jpeg = gpu_frames.encode_jpeg(frame, 90)
            decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(decoded.shape, frame.shape)
            # Channel order is preserved: the green rectangle stays green.
            self.assertGreater(decoded[75, 120, 1], 150)
            self.assertLess(decoded[75, 120, 2], 60)


if __name__ == "__main__":
    unittest.main()
