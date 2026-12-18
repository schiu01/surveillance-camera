"""Optional CUDA acceleration for full-resolution frame work: straighten warps and JPEG encoding.

On small ARM machines such as a Jetson, warping and JPEG-encoding every 4K frame on the
CPU limits capture to a few frames per second; on the GPU each takes a fraction of the
time. Everything here is optional: if CUDA, or torchvision's nvJPEG encoder, is missing
or fails its self-test, or fails later at runtime, callers get ``None`` back and use
their existing OpenCV code path instead.
"""

import logging
import os
import threading

import numpy as np

LOGGER = logging.getLogger(__name__)

_lock = threading.Lock()
_state: dict = {"checked": False, "enabled": False, "reason": None}
_grids: dict[tuple, object] = {}
_MAX_CACHED_GRIDS = 8


def _disable(reason: str) -> None:
    with _lock:
        if _state["enabled"]:
            LOGGER.warning("GPU frame processing disabled, using the CPU: %s", reason)
        _state.update(enabled=False, reason=reason, checked=True)
        _grids.clear()


def enabled() -> bool:
    """Whether full-resolution warps and JPEG encoding run on the GPU (checked once)."""
    with _lock:
        if _state["checked"]:
            return _state["enabled"]
        _state["checked"] = True
        if os.getenv("FRAME_GPU", "auto").strip().lower() in {"0", "off", "cpu", "false", "no"}:
            _state["reason"] = "disabled by FRAME_GPU"
            return False
        try:
            import torch
            from torchvision.io import encode_jpeg

            if not torch.cuda.is_available():
                raise RuntimeError("CUDA is not available to PyTorch")
            test = torch.zeros((3, 16, 16), dtype=torch.uint8, device="cuda")
            if not bytes(encode_jpeg(test, quality=75).cpu().numpy()).startswith(b"\xff\xd8"):
                raise RuntimeError("nvJPEG produced no JPEG data")
            grid = torch.zeros((1, 16, 16, 2), dtype=torch.float16, device="cuda")
            torch.nn.functional.grid_sample(test[None].half(), grid, align_corners=True)
            torch.cuda.synchronize()
        except Exception as error:  # any import/driver/kernel problem means CPU only
            _state["reason"] = str(error)
            LOGGER.info("GPU frame processing unavailable, using the CPU: %s", error)
            return False
        _state["enabled"] = True
        LOGGER.info("GPU frame processing enabled (straighten warp and JPEG encoding)")
        return True


def _grid_for(width: int, height: int, matrix: np.ndarray):
    import cv2
    import torch

    key = (width, height, matrix.round(9).tobytes())
    with _lock:
        grid = _grids.get(key)
    if grid is not None:
        return grid
    # Output pixel (x, y) samples the source at inverse(matrix) @ (x, y, 1), as warpAffine does.
    inverse = cv2.invertAffineTransform(matrix)
    ys, xs = torch.meshgrid(
        torch.arange(height, device="cuda", dtype=torch.float32),
        torch.arange(width, device="cuda", dtype=torch.float32),
        indexing="ij",
    )
    source_x = inverse[0, 0] * xs + inverse[0, 1] * ys + inverse[0, 2]
    source_y = inverse[1, 0] * xs + inverse[1, 1] * ys + inverse[1, 2]
    grid = torch.stack(
        (source_x * (2 / (width - 1)) - 1, source_y * (2 / (height - 1)) - 1), dim=-1,
    )[None].half()
    with _lock:
        if len(_grids) >= _MAX_CACHED_GRIDS:
            _grids.clear()
        _grids[key] = grid
    return grid


def warp_affine(frame: np.ndarray, matrix: np.ndarray) -> np.ndarray | None:
    """``cv2.warpAffine`` (bilinear, black border, same size) on the GPU; None if unavailable."""
    if not enabled() or frame.ndim != 3 or frame.dtype != np.uint8:
        return None
    try:
        import torch
        import torch.nn.functional as F

        height, width = frame.shape[:2]
        grid = _grid_for(width, height, matrix)
        image = torch.from_numpy(np.ascontiguousarray(frame)).cuda().permute(2, 0, 1)[None].half()
        warped = F.grid_sample(image, grid, mode="bilinear", padding_mode="zeros", align_corners=True)
        return warped[0].round_().clamp_(0, 255).to(torch.uint8).permute(1, 2, 0).contiguous().cpu().numpy()
    except Exception as error:
        _disable(f"warp failed: {error}")
        return None


def encode_jpeg(frame: np.ndarray, quality: int) -> bytes | None:
    """JPEG-encode a BGR frame with nvJPEG; None if unavailable (use ``cv2.imencode``)."""
    if not enabled() or frame.ndim != 3 or frame.shape[2] != 3 or frame.dtype != np.uint8:
        return None
    try:
        import torch
        from torchvision.io import encode_jpeg as _encode

        image = torch.from_numpy(np.ascontiguousarray(frame)).cuda()
        rgb = image.permute(2, 0, 1).flip(0).contiguous()
        return _encode(rgb, quality=quality).cpu().numpy().tobytes()
    except Exception as error:
        _disable(f"JPEG encoding failed: {error}")
        return None
