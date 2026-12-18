import io
import subprocess
import unittest
from unittest import mock

import numpy as np

from surveillance import frame_source, gst_decode
from surveillance.frame_source import GstFrameSource


class HelperFunctionTests(unittest.TestCase):
    def test_analysis_size_keeps_aspect_with_even_dimensions(self):
        self.assertEqual(gst_decode.analysis_size(4512, 2512, 1280), (1280, 712))
        self.assertEqual(gst_decode.analysis_size(3840, 2160, 1280), (1280, 720))
        self.assertEqual(gst_decode.analysis_size(704, 480, 1280), (704, 480))  # never upscales
        width, height = gst_decode.analysis_size(1001, 777, 640)
        self.assertEqual((width % 2, height % 2), (0, 0))

    def test_y4m_header_matches_what_the_reader_expects(self):
        header = gst_decode.y4m_header(1280, 712, 8)
        self.assertEqual(header, b"YUV4MPEG2 W1280 H712 F8000:1000 Ip A1:1 C420jpeg\n")
        reader = frame_source._Y4MReader(io.BytesIO(header))
        self.assertEqual((reader.width, reader.height), (1280, 712))

    def test_i420_planes_drop_row_padding(self):
        width, height, stride = 4, 2, 8
        y = np.arange(height * stride, dtype=np.uint8).reshape(height, stride)
        u = np.full((1, stride), 100, np.uint8)
        v = np.full((1, stride), 200, np.uint8)
        data = np.concatenate([y.reshape(-1), u.reshape(-1), v.reshape(-1)]).tobytes()
        offsets = [0, height * stride, height * stride + stride]
        planes = gst_decode.i420_planes(data, width, height, [stride, stride, stride], offsets)
        packed = b"".join(bytes(plane) for plane in planes)
        self.assertEqual(packed, bytes(y[:, :width].reshape(-1)) + bytes([100, 100, 200, 200]))

    def test_i420_planes_without_padding_are_views(self):
        data = bytes(range(24))  # 4x4 Y, 2x2 U, 2x2 V
        planes = gst_decode.i420_planes(data, 4, 4, [4, 2, 2], [0, 16, 20])
        self.assertEqual(b"".join(bytes(plane) for plane in planes), data)

    def test_write_all_finishes_partial_writes(self):
        written = bytearray()

        def writev(fd, views):
            chunk = bytes(views[0][:3])  # the pipe takes at most 3 bytes at a time
            written.extend(chunk)
            return len(chunk)

        with mock.patch.object(gst_decode.os, "writev", side_effect=writev):
            gst_decode._write_all(5, [b"FRAME\n", np.arange(5, dtype=np.uint8)])
        self.assertEqual(bytes(written), b"FRAME\n" + bytes(range(5)))


class GstFrameSourceTests(unittest.TestCase):
    URL = "rtsp://admin:s3cret@192.0.2.10:554/h264Preview_01_main"

    def test_url_goes_through_stdin_not_the_arguments(self):
        process = mock.MagicMock()
        with mock.patch.object(frame_source.subprocess, "Popen", return_value=process) as popen:
            GstFrameSource(self.URL, 8)._start(7)
        command = popen.call_args.args[0]
        self.assertNotIn("s3cret", " ".join(command))
        self.assertIn("--analysis-fd", command)
        self.assertEqual(popen.call_args.kwargs["pass_fds"], (7,))
        process.stdin.write.assert_called_once_with(self.URL.encode() + b"\n")
        process.stdin.close.assert_called_once()

    def test_decoder_name(self):
        self.assertEqual(GstFrameSource(self.URL, 8).decoder, "nvdec")

    def test_availability_needs_the_helper_check_to_pass(self):
        frame_source.nvdec_available.cache_clear()
        try:
            with mock.patch.object(frame_source.Path, "exists", return_value=True), \
                    mock.patch.object(frame_source.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 1, "", "no gi")):
                self.assertFalse(frame_source.nvdec_available())
            frame_source.nvdec_available.cache_clear()
            with mock.patch.object(frame_source.Path, "exists", return_value=True), \
                    mock.patch.object(frame_source.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, "ok\n", "")):
                self.assertTrue(frame_source.nvdec_available())
        finally:
            frame_source.nvdec_available.cache_clear()


if __name__ == "__main__":
    unittest.main()
