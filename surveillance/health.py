"""Application health checks, collected for the health page and the Overview notice."""

import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from surveillance.cleanup import disk_usage
from surveillance.notifications import get_whatsapp_bridge_status
from surveillance.segments import LONG_KEYFRAME_INTERVAL_SECONDS

LOGGER = logging.getLogger(__name__)

OK, WARNING, ERROR, INFO = "ok", "warning", "error", "info"
_SEVERITY = {INFO: 0, OK: 0, WARNING: 1, ERROR: 2}
# A connected camera that has not produced a frame for this long is reported as stale.
STALE_FRAME_SECONDS = 30
DISK_ERROR_PERCENT = 97.0
# More clips than this waiting for their detection boxes means processing is falling behind.
OVERLAY_BACKLOG_WARNING = 50
GPU_PROBE_CACHE_SECONDS = 60

_gpu_probe_lock = threading.Lock()
_gpu_probe_cache: tuple[float, dict[str, Any]] | None = None


def _check(key: str, title: str, status: str, summary: str, details: list | None = None) -> dict[str, Any]:
    return {"key": key, "title": title, "status": status, "summary": summary, "details": details or []}


def _detail(label: str, value: Any, status: str | None = None) -> dict[str, Any]:
    return {"label": label, "value": value, "status": status}


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _age_seconds(timestamp: str | None) -> float | None:
    if not timestamp:
        return None
    try:
        parsed = time.mktime(time.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")) - time.timezone
    except ValueError:
        return None
    return max(0.0, time.time() - parsed)


def detection_status(service: Any) -> dict[str, Any] | None:
    detector = getattr(service, "detector", None)
    status = getattr(detector, "status", None)
    return status() if callable(status) else None


def check_detection(service: Any) -> dict[str, Any]:
    status = detection_status(service)
    if status is None:
        return _check("detection", "Object detection", INFO, "No detector is running (no cameras configured).")
    details = [
        _detail("Device", status["device"]),
        _detail("Inferences since start", status["inference_count"]),
        _detail("Average inference time",
                f"{status['average_inference_ms']} ms" if status["average_inference_ms"] is not None else "—"),
        _detail("Last inference", _iso(status["last_inference_at"]) or "—"),
    ]
    if status["using_gpu"]:
        details.insert(1, _detail("GPU", status["gpu_name"]))
        return _check("detection", "Object detection", OK, f"Running on the GPU ({status['gpu_name']}).", details)
    details.insert(1, _detail("Reason", status["cpu_reason"] or "No GPU was selected.", WARNING))
    return _check(
        "detection", "Object detection", WARNING,
        "Running on the CPU. Detection is slower and uses more processor time.", details,
    )


def _probe_gpu() -> dict[str, Any]:
    """Ask nvidia-smi about the GPU; cached because it takes a moment to run."""
    global _gpu_probe_cache
    with _gpu_probe_lock:
        now = time.monotonic()
        if _gpu_probe_cache and now - _gpu_probe_cache[0] < GPU_PROBE_CACHE_SECONDS:
            return _gpu_probe_cache[1]
        result: dict[str, Any]
        executable = shutil.which("nvidia-smi")
        if executable is None:
            result = {"available": False, "installed": False, "error": "nvidia-smi is not installed."}
        else:
            try:
                completed = subprocess.run(
                    [executable, "--query-gpu=name,driver_version,utilization.gpu,memory.used,memory.total,temperature.gpu",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=5,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                result = {"available": False, "installed": True, "error": str(error)}
            else:
                if completed.returncode != 0:
                    message = (completed.stdout + completed.stderr).strip().splitlines()
                    result = {"available": False, "installed": True,
                              "error": " ".join(message[:2]) or f"nvidia-smi exited with {completed.returncode}"}
                else:
                    gpus = []
                    for line in completed.stdout.strip().splitlines():
                        fields = [field.strip() for field in line.split(",")]
                        if len(fields) == 6:
                            gpus.append(dict(zip(
                                ("name", "driver_version", "utilization_percent", "memory_used_mib",
                                 "memory_total_mib", "temperature_c"), fields,
                            )))
                    result = {"available": bool(gpus), "installed": True, "gpus": gpus,
                              "error": None if gpus else "nvidia-smi reported no GPUs."}
        kernel_module = Path("/proc/driver/nvidia/version")
        try:
            first_line = kernel_module.read_text(encoding="utf-8", errors="replace").splitlines()[0]
            result["kernel_module"] = first_line.split("Kernel Module", 1)[-1].split()[0] if "Kernel Module" in first_line else first_line
        except (OSError, IndexError):
            result["kernel_module"] = None
        _gpu_probe_cache = (now, result)
        return result


def check_gpu() -> dict[str, Any]:
    probe = _probe_gpu()
    if not probe["installed"]:
        return _check("gpu", "GPU driver", INFO, "No NVIDIA driver tools found on this machine.")
    details = []
    if probe.get("kernel_module"):
        details.append(_detail("Loaded kernel module", probe["kernel_module"]))
    if not probe["available"]:
        error = probe["error"] or "The GPU is not responding."
        summary = "The NVIDIA driver is not working."
        if "mismatch" in error.lower():
            summary = "NVIDIA driver was upgraded but the machine has not been rebooted. Reboot to restore the GPU."
        details.append(_detail("nvidia-smi", error, ERROR))
        return _check("gpu", "GPU driver", ERROR, summary, details)
    for gpu in probe["gpus"]:
        details.extend([
            _detail("GPU", gpu["name"]),
            _detail("Driver version", gpu["driver_version"]),
            _detail("Utilization", f"{gpu['utilization_percent']}%"),
            _detail("Memory", f"{gpu['memory_used_mib']} / {gpu['memory_total_mib']} MiB"),
            _detail("Temperature", f"{gpu['temperature_c']} °C"),
        ])
    names = ", ".join(gpu["name"] for gpu in probe["gpus"])
    return _check("gpu", "GPU driver", OK, f"Driver is working ({names}).", details)


def check_recording(service: Any) -> dict[str, Any]:
    """Clips are cut from a stream-copied buffer of each camera's video (no encoding)."""
    workers = getattr(service, "workers", {}) or {}
    if not workers:
        return _check("recording", "Recording", INFO, "No cameras configured.")
    details = []
    saved = failed = 0
    failing, buffer_down = [], []
    for camera_id, worker in workers.items():
        name = getattr(getattr(worker, "camera", None), "name", camera_id)
        segments = getattr(worker, "segments", None)
        status = segments.status() if segments is not None else None
        if status is not None:
            if not status["enabled"]:
                details.append(_detail(name, "paused (recording or motion detection is scheduled off)"))
            elif status["last_error"]:
                buffer_down.append(name)
                details.append(_detail(name, f"video buffer not running — {status['last_error']}", ERROR))
            elif not status["running"]:
                details.append(_detail(name, "video buffer starting"))
            else:
                parts = [status["video_codec"].upper() if status["video_codec"] else "unknown codec"]
                if status["width"] and status["height"]:
                    parts.append(f"{status['width']}×{status['height']}")
                parts.append(f"audio {status['audio_codec']}" if status["audio_codec"] else "no audio")
                interval = status["keyframe_interval"]
                if interval is not None:
                    parts.append(f"keyframe every {interval:.1f}s")
                details.append(_detail(name, ", ".join(parts), OK))
                if status["video_codec"] == "hevc":
                    details.append(_detail(
                        f"{name}: H.265 clips",
                        "Play in Safari and Edge, and in Chrome where hardware HEVC decoding is "
                        "available, but not in most Firefox versions. Set the camera's main "
                        "stream to H.264 for clips that play everywhere.",
                        WARNING,
                    ))
                if interval is not None and interval > LONG_KEYFRAME_INTERVAL_SECONDS:
                    details.append(_detail(
                        f"{name}: keyframe interval",
                        f"Clips start at a keyframe, so they can begin up to {interval:.0f}s before "
                        "the event. Set the camera's I-frame interval to 2 seconds.",
                        WARNING,
                    ))
        recorder_health = getattr(getattr(worker, "recorder", None), "health", None)
        if not callable(recorder_health):
            continue
        health = recorder_health()
        saved += health["clips_saved"]
        failed += health["clips_failed"]
        if health["last_failure_at"] and (health["last_saved_at"] or 0) < health["last_failure_at"]:
            failing.append(camera_id)
            details.append(_detail(
                f"{camera_id}: last clip failed",
                f"{_iso(health['last_failure_at'])} — {health['last_failure']}", ERROR,
            ))
    details.append(_detail("Clips saved since start", saved))
    details.append(_detail("Clips failed since start", failed, WARNING if failed else None))
    overlay_warning = None
    annotator = getattr(service, "annotator", None)
    if annotator is not None:
        overlay = annotator.status()
        if not overlay["enabled"]:
            details.append(_detail("Detection boxes in clips", "off (RECORDING_OVERLAY_WIDTH=0)"))
        else:
            speed = overlay["seconds_per_clip_second"]
            details.append(_detail(
                "Detection boxes in clips",
                f"{overlay['pending']} waiting · {overlay['processed']} added since start"
                + (f" · {speed:.1f}s of processing per second of video" if speed else "")
                + f" · up to {overlay['output_width']}px wide",
            ))
            if overlay["pending"] > OVERLAY_BACKLOG_WARNING:
                overlay_warning = f"{overlay['pending']} clips are waiting for detection boxes."
            if overlay["failed"]:
                details.append(_detail(
                    "Clips left without boxes",
                    f"{overlay['failed']}" + (f" — {overlay['last_error']}" if overlay["last_error"] else ""),
                    WARNING,
                ))
    if failing:
        return _check("recording", "Recording", ERROR,
                      f"The most recent clip failed to save for: {', '.join(failing)}.", details)
    if buffer_down:
        return _check("recording", "Recording", ERROR,
                      f"Video is not being buffered for: {', '.join(buffer_down)}.", details)
    if overlay_warning:
        return _check("recording", "Recording", WARNING, overlay_warning, details)
    return _check("recording", "Recording", OK,
                  "Clips are saved from the camera's own stream.", details)


def check_cameras(service: Any, database: Any) -> dict[str, Any]:
    cameras = service.camera_list() if service is not None else []
    if not cameras:
        return _check("cameras", "Cameras", INFO, "No cameras configured.")
    try:
        latest = database.latest_event_times()
    except Exception:  # A health page must not fail because one query did.
        LOGGER.exception("Unable to read latest recording times.")
        latest = {}
    workers = getattr(service, "workers", {}) or {}
    details, problems = [], []
    for camera in cameras:
        state = camera.get("state") or "unknown"
        worker = workers.get(camera["id"])
        worker_status = worker.get_status() if worker is not None and hasattr(worker, "get_status") else {}
        frame_age = _age_seconds(worker_status.get("last_frame"))
        camera_status = OK
        parts = [state]
        if state != "connected":
            camera_status = ERROR
            problems.append(camera["name"])
        elif frame_age is not None and frame_age > STALE_FRAME_SECONDS:
            camera_status = WARNING
            problems.append(camera["name"])
            parts.append(f"no frame for {int(frame_age)}s")
        if frame_age is not None and camera_status == OK:
            parts.append(f"last frame {int(frame_age)}s ago")
        decoder = worker_status.get("decoder")
        if decoder and state == "connected":
            parts.append({"nvdec": "hardware decoding (NVDEC)", "cuda": "GPU decoding"}.get(decoder, "CPU decoding"))
        if camera.get("last_error") and state != "connected":
            parts.append(camera["last_error"])
        if camera.get("recording_active") is False:
            parts.append("recording off (schedule)")
        if camera.get("motion_active") is False:
            parts.append("motion detection off (schedule)")
        last_recording = latest.get(camera["id"])
        parts.append(f"last recording {_iso(last_recording)}" if last_recording else "no recordings yet")
        details.append(_detail(camera["name"], " · ".join(parts), camera_status))
    online = len(cameras) - len(problems)
    if not problems:
        return _check("cameras", "Cameras", OK, f"All {len(cameras)} camera(s) are streaming.", details)
    status = ERROR if online == 0 else WARNING
    return _check("cameras", "Cameras", status, f"{online} of {len(cameras)} camera(s) streaming; check {', '.join(problems)}.", details)


def check_storage(settings: Any, database: Any) -> dict[str, Any]:
    try:
        usage = disk_usage(settings.storage_dir)
    except (OSError, RuntimeError) as error:
        return _check("storage", "Storage", ERROR, f"Unable to read disk usage: {error}")
    try:
        cleanup = database.load_cleanup_settings()
        start_percent = float(cleanup.get("threshold_percent", 90))
        cleanup_enabled = bool(cleanup.get("enabled", True))
    except Exception:
        start_percent, cleanup_enabled = 90.0, True
    used = usage["used_percent"]
    details = [
        _detail("Location", str(settings.storage_dir)),
        _detail("Used", f"{used}% ({usage['used_bytes'] / 1e9:.1f} of {usage['total_bytes'] / 1e9:.1f} GB)"),
        _detail("Free", f"{usage['free_bytes'] / 1e9:.1f} GB"),
        _detail("Cleanup starts at", f"{start_percent:g}%" if cleanup_enabled else "Automatic cleanup is off",
                None if cleanup_enabled else WARNING),
    ]
    try:
        runs = database.list_cleanup_runs(limit=1)
        if runs:
            run = runs[0]
            details.append(_detail(
                "Last cleanup", f"{run.get('finished_at') or run.get('started_at')} ({run.get('status')})",
                ERROR if run.get("status") == "failed" else None,
            ))
    except Exception:
        LOGGER.exception("Unable to read cleanup history.")
    if used >= DISK_ERROR_PERCENT:
        return _check("storage", "Storage", ERROR, f"Disk is {used}% full.", details)
    if used >= start_percent:
        hint = "cleanup should free space soon" if cleanup_enabled else "automatic cleanup is off"
        return _check("storage", "Storage", WARNING, f"Disk is {used}% full; {hint}.", details)
    return _check("storage", "Storage", OK, f"Disk is {used}% full.", details)


def check_notifications(database: Any) -> dict[str, Any]:
    try:
        configuration = database.load_configuration()
    except Exception:
        configuration = {}
    whatsapp = configuration.get("whatsapp_notifications") or {}
    if not whatsapp.get("enabled"):
        return _check("notifications", "WhatsApp notifications", INFO, "WhatsApp notifications are turned off.")
    try:
        bridge = get_whatsapp_bridge_status()
    except RuntimeError as error:
        return _check("notifications", "WhatsApp notifications", ERROR, str(error))
    details = [_detail("Bridge state", bridge.get("state"))]
    if bridge.get("ready"):
        return _check("notifications", "WhatsApp notifications", OK, "The WhatsApp bridge is connected.", details)
    return _check(
        "notifications", "WhatsApp notifications", WARNING,
        "The WhatsApp bridge is not ready; it may need to be linked again from Configuration.", details,
    )


def check_process(service: Any) -> dict[str, Any]:
    details = [_detail("Process ID", os.getpid())]
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        rss_kib = int(next(line for line in status.splitlines() if line.startswith("VmRSS:")).split()[1])
        details.append(_detail("Memory (RSS)", f"{rss_kib / 1024:,.0f} MB"))
    except (OSError, StopIteration, ValueError, IndexError):
        pass
    started_at = getattr(service, "started_at", None)
    if started_at:
        uptime = int(time.time() - started_at)
        days, remainder = divmod(uptime, 86400)
        hours, remainder = divmod(remainder, 3600)
        details.append(_detail("Uptime", f"{days}d {hours}h {remainder // 60}m"))
        details.append(_detail("Started", _iso(started_at)))
    try:
        load = os.getloadavg()
        details.append(_detail("Load average (1/5/15 min)", " / ".join(f"{value:.2f}" for value in load)))
        details.append(_detail("CPU cores", os.cpu_count()))
    except OSError:
        pass
    return _check("process", "Application", OK, "The application is running.", details)


def collect_health(settings: Any, database: Any, service: Any) -> dict[str, Any]:
    checks = []
    for run in (
        lambda: check_detection(service),
        check_gpu,
        lambda: check_recording(service),
        lambda: check_cameras(service, database),
        lambda: check_storage(settings, database),
        lambda: check_notifications(database),
        lambda: check_process(service),
    ):
        try:
            checks.append(run())
        except Exception as error:
            LOGGER.exception("Health check failed.")
            checks.append(_check("unknown", "Health check", ERROR, f"A health check failed: {error}"))
    overall = max((check["status"] for check in checks), key=lambda status: _SEVERITY[status], default=OK)
    if overall == INFO:
        overall = OK
    return {"status": overall, "checked_at": _iso(time.time()), "checks": checks}
