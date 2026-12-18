#!/usr/bin/env python3
"""Decode an RTSP camera on the Jetson's hardware video decoder (NVDEC) with GStreamer.

FFmpeg cannot use NVDEC on a Jetson (its ``cuda`` decoders need ``libnvcuvid``, which
Jetson does not ship), so it decodes 4K video on the CPU at well over a core per camera.
This helper does the same job as the FFmpeg command in :mod:`surveillance.frame_source`,
through ``nvv4l2decoder``, using a few percent of one core:

* stdout: full frames as YUV4MPEG (4:2:0), scaled to at most ``--full-width`` wide
  (0 keeps the camera's resolution);
* ``--analysis-fd``: frames scaled to at most ``--analysis-width`` wide, also YUV4MPEG;
* ``--jpeg-fd`` (optional): the full frame as JPEG, made by the NVJPG hardware encoder,
  each one preceded by a ``JPEG <length>\n`` line. Off until ``jpeg on`` arrives on
  stdin, and off again after ``jpeg off``, so it costs nothing while nobody watches.

The two YUV outputs carry the same frames in the same order, at most ``--fps`` per
second. Scaling is done by the VIC hardware, so the CPU only copies the result out.

It runs under the system Python, which has the GStreamer bindings (``python3-gi``); the
application's virtualenv does not. It imports nothing from the application. The camera
URL, which holds the camera's password, is read from the first line of stdin rather than
the command line, where any local user could read it.

``--check`` exits 0 when everything this helper needs is installed.
"""

import argparse
import os
import signal
import sys
import threading

REQUIRED_ELEMENTS = (
    "rtspsrc", "rtph264depay", "rtph265depay", "h264parse", "h265parse", "nvv4l2decoder",
    "nvvidconv", "videorate", "tee", "queue", "capsfilter", "appsink", "valve", "nvjpegenc",
)
_DEPAYLOADERS = {"H264": ("rtph264depay", "h264parse"), "H265": ("rtph265depay", "h265parse")}
RTSP_TIMEOUT_MICROSECONDS = 10_000_000
# nvvidconv scales with nearest-neighbour by default, which aliases badly when shrinking
# 4K to the analysis size. 5-tap matches 10-tap quality here, and the VIC hardware does
# the filtering, not the CPU.
INTERPOLATION = int(os.environ.get("GST_DECODE_INTERPOLATION", "2"))


def _load_gstreamer():
    import gi

    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import GLib, Gst, GstVideo

    Gst.init(None)
    return GLib, Gst, GstVideo


def check() -> int:
    try:
        import numpy  # noqa: F401

        _, Gst, _ = _load_gstreamer()
    except Exception as error:  # ImportError, ValueError from require_version, ...
        print(f"GStreamer is unavailable: {error}", file=sys.stderr)
        return 1
    missing = [name for name in REQUIRED_ELEMENTS if Gst.ElementFactory.find(name) is None]
    if missing:
        print(f"Missing GStreamer elements: {', '.join(missing)}", file=sys.stderr)
        return 1
    print("ok")
    return 0


def analysis_size(width: int, height: int, max_width: int) -> tuple[int, int]:
    """The analysis frame size: at most ``max_width`` wide, same aspect, even dimensions."""
    target_width = min(width, max_width) // 2 * 2
    target_height = max(2, round(height * target_width / width / 2) * 2)
    return target_width, target_height


def scaled_size(width: int, height: int, max_width: int) -> tuple[int, int]:
    """``(width, height)`` limited to ``max_width`` wide (0: unchanged), same aspect, even."""
    if max_width <= 0 or max_width >= width:
        return width // 2 * 2, height // 2 * 2
    return analysis_size(width, height, max_width)


def jpeg_header(length: int) -> bytes:
    return f"JPEG {length}\n".encode("ascii")


def y4m_header(width: int, height: int, fps: float) -> bytes:
    rate = f"{round(fps * 1000)}:1000"
    return f"YUV4MPEG2 W{width} H{height} F{rate} Ip A1:1 C420jpeg\n".encode("ascii")


def i420_planes(data, width: int, height: int, strides, offsets) -> list:
    """The Y, U and V planes of a mapped I420 buffer, without row padding.

    Unpadded planes are views into ``data`` (no copy); padded ones are copied row by row.
    Written one after another they form a tightly packed I420 frame.
    """
    import numpy as np

    raw = np.frombuffer(data, dtype=np.uint8)
    planes = []
    for index, (plane_width, plane_height) in enumerate(
        ((width, height), ((width + 1) // 2, (height + 1) // 2), ((width + 1) // 2, (height + 1) // 2))
    ):
        stride, offset = strides[index], offsets[index]
        if stride == plane_width:
            planes.append(raw[offset:offset + plane_width * plane_height])
        else:
            rows = raw[offset:offset + stride * plane_height].reshape(plane_height, stride)
            planes.append(np.ascontiguousarray(rows[:, :plane_width]).reshape(-1))
    return planes


def _write_all(fd: int, chunks) -> None:
    views = [memoryview(chunk).cast("B") for chunk in chunks]
    while views:
        written = os.writev(fd, views)
        while views and written >= len(views[0]):
            written -= len(views[0])
            views.pop(0)
        if views and written:
            views[0] = views[0][written:]


class Decoder:
    def __init__(
        self, url: str, fps: float, analysis_width: int, video_fd: int, analysis_fd: int,
        full_width: int = 0, jpeg_fd: int | None = None, jpeg_quality: int = 75,
    ):
        self.GLib, self.Gst, self.GstVideo = _load_gstreamer()
        Gst = self.Gst
        self.url = url
        self.fps = fps
        self.analysis_width = analysis_width
        self.full_width = full_width
        self.jpeg_fd = jpeg_fd
        self.exit_code = 0
        self.loop = self.GLib.MainLoop()
        self._stopping = threading.Event()

        self.pipeline = Gst.Pipeline.new("camera")
        self.source = self._make("rtspsrc", location=url, protocols="tcp", latency=200,
                                 timeout=RTSP_TIMEOUT_MICROSECONDS,
                                 **{"tcp-timeout": RTSP_TIMEOUT_MICROSECONDS})
        self.decoder = self._make("nvv4l2decoder")
        # A framerate cap (not max-rate, which keeps every third frame of a 20 fps camera,
        # 6.7 fps) gives the requested rate, like FFmpeg's fps filter.
        rate = self._make("videorate", **{"drop-only": True})
        rate_caps = self._make("capsfilter", caps=Gst.Caps.from_string(
            f"video/x-raw(memory:NVMM),framerate={round(fps * 1000)}/1000"
        ))
        tee = self._make("tee")
        self.full_caps = self._make("capsfilter")
        self.analysis_caps = self._make("capsfilter")
        branches = []
        for caps, fd in ((self.full_caps, video_fd), (self.analysis_caps, analysis_fd)):
            queue = self._make("queue", **{"max-size-buffers": 3, "max-size-time": 0, "max-size-bytes": 0})
            convert = self._make("nvvidconv", **{"interpolation-method": INTERPOLATION})
            sink = self._make("appsink", **{"emit-signals": True, "sync": True, "max-buffers": 2})
            sink.connect("new-sample", self._on_sample, {"fd": fd, "header": False})
            branches.append((queue, convert, caps, sink))
        self._link(self.decoder, rate, rate_caps, tee)
        for queue, convert, caps, sink in branches:
            self._link(queue, convert, caps, sink)
            tee.link(queue)

        # Live-view JPEGs from the NVJPG engine, straight from decoder memory. The leaky
        # queue means a slow reader never holds up the other outputs; the valve keeps the
        # branch idle (nothing scaled or encoded) until the application asks for JPEGs.
        self.valve = None
        self.jpeg_caps = None
        if jpeg_fd is not None:
            queue = self._make("queue", leaky=2, **{"max-size-buffers": 1, "max-size-time": 0, "max-size-bytes": 0})
            # Pass caps and other sticky events while closed, so the branch is already
            # negotiated when it opens (dropping them too stalls the whole pipeline).
            self.valve = self._make("valve", drop=True, **{"drop-mode": 1})
            convert = self._make("nvvidconv", **{"interpolation-method": INTERPOLATION})
            self.jpeg_caps = self._make("capsfilter")
            encoder = self._make("nvjpegenc", quality=jpeg_quality)
            # async=False: this sink gets nothing while the valve is closed, and the pipeline
            # would otherwise wait for it before starting the clock the other outputs pace by.
            sink = self._make("appsink", **{"emit-signals": True, "sync": False, "async": False,
                                            "max-buffers": 1, "drop": True})
            sink.connect("new-sample", self._on_jpeg)
            self._link(queue, self.valve, convert, self.jpeg_caps, encoder, sink)
            tee.link(queue)

        self.source.connect("select-stream", self._select_stream)
        self.source.connect("pad-added", self._on_pad_added)
        # Size the outputs from the decoded video before its caps reach the converters.
        self.decoder.get_static_pad("src").add_probe(
            Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_decoder_event
        )
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)

    def _make(self, factory: str, **properties):
        element = self.Gst.ElementFactory.make(factory, None)
        if element is None:
            raise RuntimeError(f"GStreamer element {factory} is not installed")
        for name, value in properties.items():
            element.set_property(name, value)
        self.pipeline.add(element)
        return element

    @staticmethod
    def _link(*elements) -> None:
        for upstream, downstream in zip(elements, elements[1:]):
            if not upstream.link(downstream):
                raise RuntimeError(f"Cannot link {upstream.get_name()} to {downstream.get_name()}")

    def _select_stream(self, source, number, caps) -> bool:
        # Only the video stream: an unlinked audio stream would stop the whole pipeline.
        return caps.get_structure(0).get_value("media") == "video"

    def _on_pad_added(self, source, pad) -> None:
        structure = pad.get_current_caps().get_structure(0)
        if structure.get_value("media") != "video":
            return
        encoding = (structure.get_value("encoding-name") or "").upper()
        if encoding not in _DEPAYLOADERS:
            self._fail(f"Unsupported camera video codec {encoding or 'unknown'} (H.264 or H.265 needed)")
            return
        depay_name, parse_name = _DEPAYLOADERS[encoding]
        depay, parse = self._make(depay_name), self._make(parse_name)
        self._link(depay, parse, self.decoder)
        for element in (depay, parse):
            element.sync_state_with_parent()
        if pad.link(depay.get_static_pad("sink")) != self.Gst.PadLinkReturn.OK:
            self._fail("Cannot link the camera stream to the decoder")

    def _on_decoder_event(self, pad, info):
        event = info.get_event()
        if event is not None and event.type == self.Gst.EventType.CAPS:
            structure = event.parse_caps().get_structure(0)
            width, height = structure.get_value("width"), structure.get_value("height")
            analysis_width, analysis_height = analysis_size(width, height, self.analysis_width)
            full_width, full_height = scaled_size(width, height, self.full_width)
            self.full_caps.set_property("caps", self.Gst.Caps.from_string(
                f"video/x-raw,format=I420,width={full_width},height={full_height}"
            ))
            if self.jpeg_caps is not None:
                self.jpeg_caps.set_property("caps", self.Gst.Caps.from_string(
                    f"video/x-raw(memory:NVMM),format=I420,width={full_width},height={full_height}"
                ))
            self.analysis_caps.set_property("caps", self.Gst.Caps.from_string(
                f"video/x-raw,format=I420,width={analysis_width},height={analysis_height}"
            ))
        return self.Gst.PadProbeReturn.OK

    def _on_sample(self, sink, output):
        sample = sink.emit("pull-sample")
        if sample is None or self._stopping.is_set():
            return self.Gst.FlowReturn.EOS
        info = self.GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        buffer = sample.get_buffer()
        meta = self.GstVideo.buffer_get_video_meta(buffer)
        strides = list(meta.stride) if meta is not None else list(info.stride)
        offsets = list(meta.offset) if meta is not None else list(info.offset)
        ok, mapped = buffer.map(self.Gst.MapFlags.READ)
        if not ok:
            self._fail("Cannot read a decoded frame")
            return self.Gst.FlowReturn.ERROR
        try:
            chunks = [b"FRAME\n", *i420_planes(mapped.data, info.width, info.height, strides, offsets)]
            if not output["header"]:
                chunks.insert(0, y4m_header(info.width, info.height, self.fps))
                output["header"] = True
            _write_all(output["fd"], chunks)
        except OSError:
            # The application closed the pipe: it no longer wants frames.
            self.stop(0)
            return self.Gst.FlowReturn.EOS
        finally:
            buffer.unmap(mapped)
        return self.Gst.FlowReturn.OK

    def _on_jpeg(self, sink):
        sample = sink.emit("pull-sample")
        if sample is None or self._stopping.is_set():
            return self.Gst.FlowReturn.EOS
        buffer = sample.get_buffer()
        ok, mapped = buffer.map(self.Gst.MapFlags.READ)
        if not ok:
            return self.Gst.FlowReturn.OK  # skip this picture; the next one may map
        try:
            _write_all(self.jpeg_fd, [jpeg_header(len(mapped.data)), mapped.data])
        except OSError:
            self.stop(0)
            return self.Gst.FlowReturn.EOS
        finally:
            buffer.unmap(mapped)
        return self.Gst.FlowReturn.OK

    def set_jpeg(self, enabled: bool) -> None:
        if self.valve is not None:
            self.valve.set_property("drop", not enabled)

    def read_commands(self, stream) -> None:
        """Apply ``jpeg on`` / ``jpeg off`` lines from the application until it closes stdin."""
        for line in stream:
            command = line.strip().lower()
            if command in ("jpeg on", "jpeg off"):
                self.set_jpeg(command == "jpeg on")

    def _on_message(self, bus, message) -> None:
        if message.type == self.Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            self._fail(f"{message.src.get_name()}: {error.message}")
        elif message.type == self.Gst.MessageType.EOS:
            print("The camera stream ended.", file=sys.stderr)
            self.stop(1)

    def _fail(self, message: str) -> None:
        print(message, file=sys.stderr, flush=True)
        self.stop(1)

    def stop(self, code: int) -> None:
        if not self._stopping.is_set():
            self._stopping.set()
            self.exit_code = code
            self.GLib.idle_add(self.loop.quit)

    def run(self) -> int:
        self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGTERM, lambda: self.stop(0) or False)
        self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGINT, lambda: self.stop(0) or False)
        if self.pipeline.set_state(self.Gst.State.PLAYING) == self.Gst.StateChangeReturn.FAILURE:
            print("Unable to start the GStreamer pipeline.", file=sys.stderr)
            return 1
        self.loop.run()
        return self.exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--fps", type=float, default=8.0)
    parser.add_argument("--analysis-width", type=int, default=1280)
    parser.add_argument("--analysis-fd", type=int)
    parser.add_argument("--full-width", type=int, default=0)
    parser.add_argument("--jpeg-fd", type=int)
    parser.add_argument("--jpeg-quality", type=int, default=75)
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.analysis_fd is None:
        parser.error("--analysis-fd is required")
    # Keep stdout for video only: libraries such as nvv4l2decoder print to it.
    video_fd = os.dup(1)
    os.dup2(2, 1)
    url = sys.stdin.readline().strip()
    if not url:
        print("No camera URL on stdin.", file=sys.stderr)
        return 1
    decoder = Decoder(
        url, args.fps, args.analysis_width, video_fd, args.analysis_fd,
        args.full_width, args.jpeg_fd, args.jpeg_quality,
    )
    threading.Thread(target=decoder.read_commands, args=(sys.stdin,), daemon=True).start()
    code = decoder.run()
    # Tearing a live pipeline down can block on the network; the process is exiting anyway.
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    sys.exit(main())
