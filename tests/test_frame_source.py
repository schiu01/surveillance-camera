import io
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import cv2
import numpy as np

from surveillance import camera as camera_module
from surveillance.camera import HARDWARE_RETRY_SECONDS, CameraWorker
from surveillance.detection import Detection, scale_detections
from surveillance.frame_source import (
    FFmpegFrameSource, FramePair, FrameSourceError, _Y4MReader, build_command, yuv_to_bgr,
)


def _y4m(frames: list[np.ndarray]) -> bytes:
    height, width = frames[0].shape[:2]
    data = f"YUV4MPEG2 W{width} H{height} F8:1 Ip A0:0 C420jpeg XYSCSS=420JPEG\n".encode()
    for frame in frames:
        data += b"FRAME\n" + cv2.cvtColor(frame, cv2.COLOR_BGR2YUV_I420).tobytes()
    return data


class Y4MReaderTests(unittest.TestCase):
    def test_reads_yuv_frames_until_end_of_stream(self):
        red = np.zeros((48, 64, 3), np.uint8)
        red[:, :] = (0, 0, 255)
        reader = _Y4MReader(io.BytesIO(_y4m([red, red])))

        self.assertEqual((reader.width, reader.height), (64, 48))
        for _ in range(2):
            yuv = reader.read()
            self.assertEqual(yuv.shape, (72, 64))
            np.testing.assert_allclose(yuv_to_bgr(yuv)[24, 32], (0, 0, 255), atol=6)
        self.assertIsNone(reader.read())

    def test_previous_frame_survives_reading_the_next(self):
        black, white = np.zeros((16, 16, 3), np.uint8), np.full((16, 16, 3), 255, np.uint8)
        reader = _Y4MReader(io.BytesIO(_y4m([black, white])))
        first = reader.read()
        reader.read()
        self.assertLess(int(yuv_to_bgr(first).max()), 10)

    def test_frame_pair_converts_only_on_request_and_once(self):
        frame = np.zeros((32, 48, 3), np.uint8)
        yuv = _Y4MReader(io.BytesIO(_y4m([frame]))).read()
        pair = FramePair(yuv, yuv)
        self.assertEqual(pair.full_size, (48, 32))
        with mock.patch("surveillance.frame_source.yuv_to_bgr", wraps=yuv_to_bgr) as convert:
            self.assertIs(pair.analysis(), pair.analysis())
            self.assertEqual(convert.call_count, 1)
            pair.full()
            self.assertEqual(convert.call_count, 2)

    def test_truncated_frame_is_end_of_stream(self):
        frame = np.zeros((16, 16, 3), np.uint8)
        reader = _Y4MReader(io.BytesIO(_y4m([frame])[:-10]))
        self.assertIsNone(reader.read())

    def test_missing_header_is_an_error(self):
        with self.assertRaises(FrameSourceError):
            _Y4MReader(io.BytesIO(b""))


class BuildCommandTests(unittest.TestCase):
    def test_cuda_pipeline_decodes_drops_and_scales_on_the_gpu(self):
        command = build_command("ffmpeg", ["-i", "camera.ffconcat"], 8.0, 5, use_cuda=True)
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("-hwaccel", command)
        self.assertTrue(graph.startswith("[0:v]fps=8,"))
        self.assertEqual(graph.count("scale_cuda"), 2)
        self.assertEqual(command[-1], "pipe:5")

    def test_cpu_pipeline_has_no_cuda(self):
        command = build_command("ffmpeg", ["-i", "camera.ffconcat"], 5.0, 5, use_cuda=False)
        self.assertNotIn("-hwaccel", command)
        self.assertNotIn("cuda", " ".join(command))

    def test_error_lines_never_keep_credentials(self):
        source = FFmpegFrameSource("ffmpeg", "rtsp://user:secret@cam/stream", 8, False)
        stream = io.BytesIO(
            b"[hevc @ 0x1] Skipping invalid undecodable NALU: 1\n"
            b"rtsp://user:secret@cam/stream: Connection refused\n"
            b"Error opening rtsp://other:pw@cam/x\n"
        )
        source._drain_errors(stream)
        self.assertNotIn("secret", " ".join(source._errors))
        self.assertNotIn("pw@", source.last_error())
        self.assertIn("rtsp://***@cam/x", source.last_error())


class ScaleDetectionsTests(unittest.TestCase):
    def test_boxes_are_mapped_to_full_resolution(self):
        detection = Detection("person", "person", 0.9, (10, 20, 30, 40))
        [scaled] = scale_detections([detection], 3.0, 2.5)
        self.assertEqual(scaled.box, (30, 50, 90, 100))
        self.assertEqual(scaled.label, "person")


class FakeSource:
    def __init__(self, ok: bool, use_cuda: bool):
        self.ok = ok
        self.use_cuda = use_cuda
        self.closed = False

    def open(self):
        if not self.ok:
            raise FrameSourceError("no video")

    def read(self):
        return ("full", "analysis") if self.ok else None

    def last_error(self):
        return ""

    def close(self):
        self.closed = True


class DecoderFallbackTests(unittest.TestCase):
    def _worker(self):
        worker = CameraWorker.__new__(CameraWorker)
        worker.camera = SimpleNamespace(id="front", rtsp_url="rtsp://cam")
        worker.settings = SimpleNamespace(ffmpeg_path="ffmpeg", capture_fps=8)
        worker.hardware_decoder = "nvdec"
        worker._hardware_failed_at = None
        worker._source = None
        worker._source_lock = threading.Lock()
        worker.stop_event = threading.Event()
        worker.status_lock = threading.Lock()
        worker.status = {}
        return worker

    def _open(self, worker, gpu_works: bool, cpu_works: bool):
        created = []

        def factory(use_hardware):
            created.append(FakeSource(gpu_works if use_hardware else cpu_works, use_hardware))
            return created[-1]

        with mock.patch.object(worker, "_new_source", side_effect=factory), \
                mock.patch.object(worker.stop_event, "wait"):
            result = worker._open_source()
        return result, created

    def test_gpu_is_used_when_it_works(self):
        worker = self._worker()
        result, created = self._open(worker, gpu_works=True, cpu_works=True)
        self.assertTrue(result[0].use_cuda)
        self.assertEqual(result[1], ("full", "analysis"))

    def test_gpu_failure_falls_back_to_cpu_for_a_while(self):
        worker = self._worker()
        result, created = self._open(worker, gpu_works=False, cpu_works=True)
        self.assertIsNone(result)
        self.assertTrue(created[0].closed)
        result, created = self._open(worker, gpu_works=False, cpu_works=True)
        self.assertFalse(result[0].use_cuda)

        worker._hardware_failed_at -= HARDWARE_RETRY_SECONDS
        result, created = self._open(worker, gpu_works=True, cpu_works=True)
        self.assertTrue(result[0].use_cuda)
        self.assertIsNone(worker._hardware_failed_at)

    def test_unreachable_camera_does_not_blame_the_gpu(self):
        worker = self._worker()
        self._open(worker, gpu_works=False, cpu_works=False)  # GPU attempt
        self._open(worker, gpu_works=False, cpu_works=False)  # CPU attempt
        self.assertIsNone(worker._hardware_failed_at)
        self.assertEqual(worker.status["state"], "disconnected")


if __name__ == "__main__":
    unittest.main()
