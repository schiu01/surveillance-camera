"""Compose the latest frames from several cameras into one stitched JPEG."""

import math
import re
import uuid
from dataclasses import dataclass

import cv2
import numpy as np

LAYOUTS = ("grid", "horizontal", "vertical")
DEFAULT_LAYOUT = "grid"
DEFAULT_MAX_WIDTH = 1920
MIN_OUTPUT_WIDTH = 320
MAX_OUTPUT_WIDTH = 3840
TILE_ASPECT = 16 / 9
BACKGROUND = (16, 11, 8)
LABEL_BACKGROUND = (38, 28, 20)
LABEL_COLOR = (240, 237, 232)
MISSING_COLOR = (161, 144, 130)
FIT_MODES = ("contain", "cover", "stretch")
MAX_CUSTOM_LAYOUTS = 20
MAX_LAYOUT_TILES = 16
MIN_CANVAS_SIZE = 160
MAX_CANVAS_SIZE = 3840
MIN_TILE_FRACTION = 0.02
_LAYOUT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,40}")


@dataclass(frozen=True)
class StitchSource:
    name: str
    jpeg: bytes | None


def grid_shape(count: int, layout: str) -> tuple[int, int]:
    """Return (columns, rows) for the requested layout and tile count."""
    if count < 1:
        raise ValueError("At least one camera is required.")
    if layout == "horizontal":
        return count, 1
    if layout == "vertical":
        return 1, count
    if layout != "grid":
        raise ValueError(f"Unsupported layout: {layout}")
    columns = math.ceil(math.sqrt(count))
    return columns, math.ceil(count / columns)


def tile_size(count: int, layout: str, max_width: int) -> tuple[int, int]:
    columns, _ = grid_shape(count, layout)
    width = max(2, (max_width // columns) // 2 * 2)
    return width, max(2, round(width / TILE_ASPECT) // 2 * 2)


class FrameStitcher:
    """Stitch camera frames, reusing decoded tiles while a camera's JPEG is unchanged."""

    def __init__(self, layout: str = DEFAULT_LAYOUT, max_width: int = DEFAULT_MAX_WIDTH):
        if layout not in LAYOUTS:
            raise ValueError(f"Unsupported layout: {layout}")
        self.layout = layout
        self.max_width = max(MIN_OUTPUT_WIDTH, min(MAX_OUTPUT_WIDTH, int(max_width)))
        self._tile_cache: dict[int, tuple[bytes | None, str, np.ndarray]] = {}

    def stitch(self, sources: list[StitchSource], quality: int = 75) -> bytes:
        canvas = self.compose(sources)
        encoded, jpeg = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not encoded:
            raise RuntimeError("Unable to encode the stitched frame.")
        return jpeg.tobytes()

    def compose(self, sources: list[StitchSource]) -> np.ndarray:
        columns, rows = grid_shape(len(sources), self.layout)
        width, height = tile_size(len(sources), self.layout, self.max_width)
        canvas = np.full((rows * height, columns * width, 3), BACKGROUND, dtype=np.uint8)
        for index, source in enumerate(sources):
            row, column = divmod(index, columns)
            y, x = row * height, column * width
            canvas[y:y + height, x:x + width] = self._tile(index, source, width, height)
        # Thin separators make tile edges readable when neighbouring scenes are similar.
        for column in range(1, columns):
            canvas[:, column * width - 1:column * width + 1] = BACKGROUND
        for row in range(1, rows):
            canvas[row * height - 1:row * height + 1, :] = BACKGROUND
        return canvas

    def _tile(self, index: int, source: StitchSource, width: int, height: int) -> np.ndarray:
        cached = self._tile_cache.get(index)
        if (
            cached is not None
            and cached[0] is source.jpeg
            and cached[1] == source.name
            and cached[2].shape[:2] == (height, width)
        ):
            return cached[2]
        tile = self._render_tile(source, width, height)
        self._tile_cache[index] = (source.jpeg, source.name, tile)
        return tile

    @staticmethod
    def _render_tile(source: StitchSource, width: int, height: int) -> np.ndarray:
        frame = None
        if source.jpeg:
            frame = cv2.imdecode(np.frombuffer(source.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            tile = _no_signal_tile(width, height)
        else:
            tile = np.full((height, width, 3), BACKGROUND, dtype=np.uint8)
            frame_height, frame_width = frame.shape[:2]
            scale = min(width / frame_width, height / frame_height)
            fitted_width = max(1, round(frame_width * scale))
            fitted_height = max(1, round(frame_height * scale))
            resized = cv2.resize(frame, (fitted_width, fitted_height), interpolation=cv2.INTER_AREA)
            top = (height - fitted_height) // 2
            left = (width - fitted_width) // 2
            tile[top:top + fitted_height, left:left + fitted_width] = resized
        _draw_label(tile, source.name, width)
        return tile


@dataclass(frozen=True)
class LayoutTile:
    camera_id: str
    x: float
    y: float
    width: float
    height: float
    crop: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    fit: str = "cover"


@dataclass(frozen=True)
class CustomLayout:
    id: str
    name: str
    width: int
    height: int
    show_labels: bool
    tiles: tuple[LayoutTile, ...]

    @classmethod
    def from_dict(cls, values: dict) -> "CustomLayout":
        return cls(
            id=values["id"],
            name=values["name"],
            width=int(values["width"]),
            height=int(values["height"]),
            show_labels=bool(values.get("show_labels", True)),
            tiles=tuple(
                LayoutTile(
                    camera_id=tile["camera_id"],
                    x=tile["x"], y=tile["y"], width=tile["width"], height=tile["height"],
                    crop=tuple(tile.get("crop", (0.0, 0.0, 1.0, 1.0))),
                    fit=tile.get("fit", "cover"),
                )
                for tile in values["tiles"]
            ),
        )


def _fraction(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number.")
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 1:
        raise ValueError(f"{label} must be between 0 and 1.")
    return round(value, 4)


def validate_custom_layout(payload: object, camera_ids: set[str]) -> dict:
    """Validate one user-defined layout; positions, sizes and crops are fractions (0–1)."""
    if not isinstance(payload, dict):
        raise ValueError("Each stitched layout must be an object.")
    name = payload.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 60:
        raise ValueError("Each stitched layout needs a name of up to 60 characters.")
    layout_id = payload.get("id") or uuid.uuid4().hex[:12]
    if not isinstance(layout_id, str) or not _LAYOUT_ID_PATTERN.fullmatch(layout_id):
        raise ValueError("Stitched layout IDs may contain only letters, digits, - and _.")
    sizes = []
    for key in ("width", "height"):
        value = payload.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not MIN_CANVAS_SIZE <= value <= MAX_CANVAS_SIZE:
            raise ValueError(
                f"Layout {key} must be a whole number from {MIN_CANVAS_SIZE} to {MAX_CANVAS_SIZE} pixels."
            )
        sizes.append(value // 2 * 2)
    show_labels = payload.get("show_labels", True)
    if not isinstance(show_labels, bool):
        raise ValueError("show_labels must be a boolean.")
    tiles = payload.get("tiles")
    if not isinstance(tiles, list) or not 1 <= len(tiles) <= MAX_LAYOUT_TILES:
        raise ValueError(f"Each stitched layout needs 1 to {MAX_LAYOUT_TILES} camera tiles.")
    validated_tiles = []
    for tile in tiles:
        if not isinstance(tile, dict):
            raise ValueError("Each layout tile must be an object.")
        camera_id = tile.get("camera_id")
        if camera_id not in camera_ids:
            raise ValueError("Layout tiles must reference a configured camera.")
        x, y = _fraction(tile.get("x"), "Tile X"), _fraction(tile.get("y"), "Tile Y")
        width = _fraction(tile.get("width"), "Tile width")
        height = _fraction(tile.get("height"), "Tile height")
        if width < MIN_TILE_FRACTION or height < MIN_TILE_FRACTION:
            raise ValueError("Tiles must be at least 2% of the canvas in each direction.")
        if x + width > 1.0001 or y + height > 1.0001:
            raise ValueError("Tiles must stay inside the canvas.")
        crop = tile.get("crop", [0, 0, 1, 1])
        if not isinstance(crop, list) or len(crop) != 4:
            raise ValueError("Tile crop must be [left, top, right, bottom].")
        crop = [_fraction(value, "Crop") for value in crop]
        if crop[2] - crop[0] < MIN_TILE_FRACTION or crop[3] - crop[1] < MIN_TILE_FRACTION:
            raise ValueError("Crop right/bottom must be larger than left/top.")
        fit = tile.get("fit", "cover")
        if fit not in FIT_MODES:
            raise ValueError("Tile fit must be contain, cover, or stretch.")
        validated_tiles.append({
            "camera_id": camera_id, "x": x, "y": y, "width": width, "height": height,
            "crop": crop, "fit": fit,
        })
    return {
        "id": layout_id, "name": name.strip(), "width": sizes[0], "height": sizes[1],
        "show_labels": show_labels, "tiles": validated_tiles,
    }


def validate_custom_layouts(payload: object, camera_ids: set[str]) -> list[dict]:
    if not isinstance(payload, list) or len(payload) > MAX_CUSTOM_LAYOUTS:
        raise ValueError(f"Save up to {MAX_CUSTOM_LAYOUTS} stitched layouts.")
    layouts = [validate_custom_layout(item, camera_ids) for item in payload]
    if len({layout["id"] for layout in layouts}) != len(layouts):
        raise ValueError("Stitched layout IDs must be unique.")
    return layouts


class CustomLayoutStitcher:
    """Render a user-defined layout: each tile shows a cropped camera region at a set position."""

    def __init__(self, layout: CustomLayout):
        self.layout = layout
        self._tile_cache: dict[int, tuple[bytes | None, str, np.ndarray]] = {}

    def stitch(self, sources: dict[str, StitchSource], quality: int = 80) -> bytes:
        encoded, jpeg = cv2.imencode(".jpg", self.compose(sources), [cv2.IMWRITE_JPEG_QUALITY, quality])
        if not encoded:
            raise RuntimeError("Unable to encode the stitched frame.")
        return jpeg.tobytes()

    def compose(self, sources: dict[str, StitchSource]) -> np.ndarray:
        layout = self.layout
        canvas = np.full((layout.height, layout.width, 3), BACKGROUND, dtype=np.uint8)
        # Tiles are drawn in order, so later tiles sit on top where they overlap.
        for index, tile in enumerate(layout.tiles):
            x1 = round(tile.x * layout.width)
            y1 = round(tile.y * layout.height)
            x2 = min(layout.width, round((tile.x + tile.width) * layout.width))
            y2 = min(layout.height, round((tile.y + tile.height) * layout.height))
            if x2 - x1 < 2 or y2 - y1 < 2:
                continue
            source = sources.get(tile.camera_id, StitchSource(tile.camera_id, None))
            canvas[y1:y2, x1:x2] = self._tile(index, tile, source, x2 - x1, y2 - y1)
        return canvas

    def _tile(self, index: int, tile: LayoutTile, source: StitchSource, width: int, height: int) -> np.ndarray:
        cached = self._tile_cache.get(index)
        if cached is not None and cached[0] is source.jpeg and cached[1] == source.name:
            return cached[2]
        rendered = self._render(tile, source, width, height)
        self._tile_cache[index] = (source.jpeg, source.name, rendered)
        return rendered

    def _render(self, tile: LayoutTile, source: StitchSource, width: int, height: int) -> np.ndarray:
        frame = None
        if source.jpeg:
            frame = cv2.imdecode(np.frombuffer(source.jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            output = _no_signal_tile(width, height)
            if self.layout.show_labels:
                _draw_label(output, source.name, width)
            return output
        frame_height, frame_width = frame.shape[:2]
        left, top, right, bottom = tile.crop
        cx1 = min(frame_width - 1, round(left * frame_width))
        cy1 = min(frame_height - 1, round(top * frame_height))
        cx2 = max(cx1 + 1, round(right * frame_width))
        cy2 = max(cy1 + 1, round(bottom * frame_height))
        region = frame[cy1:cy2, cx1:cx2]
        region_height, region_width = region.shape[:2]
        output = np.full((height, width, 3), BACKGROUND, dtype=np.uint8)
        if tile.fit == "stretch":
            output = cv2.resize(region, (width, height), interpolation=cv2.INTER_AREA)
        elif tile.fit == "cover":
            scale = max(width / region_width, height / region_height)
            scaled = cv2.resize(
                region,
                (max(width, round(region_width * scale)), max(height, round(region_height * scale))),
                interpolation=cv2.INTER_AREA,
            )
            offset_y = (scaled.shape[0] - height) // 2
            offset_x = (scaled.shape[1] - width) // 2
            output = scaled[offset_y:offset_y + height, offset_x:offset_x + width]
        else:
            scale = min(width / region_width, height / region_height)
            fitted_width = max(1, round(region_width * scale))
            fitted_height = max(1, round(region_height * scale))
            scaled = cv2.resize(region, (fitted_width, fitted_height), interpolation=cv2.INTER_AREA)
            top_offset = (height - fitted_height) // 2
            left_offset = (width - fitted_width) // 2
            output[top_offset:top_offset + fitted_height, left_offset:left_offset + fitted_width] = scaled
        output = np.ascontiguousarray(output)
        if self.layout.show_labels:
            _draw_label(output, source.name, width)
        return output


def _no_signal_tile(width: int, height: int) -> np.ndarray:
    tile = np.full((height, width, 3), BACKGROUND, dtype=np.uint8)
    scale_text = max(0.4, width / 1100) * 1.2
    message = "No signal"
    (text_width, text_height), _ = cv2.getTextSize(message, cv2.FONT_HERSHEY_SIMPLEX, scale_text, 2)
    cv2.putText(
        tile, message, ((width - text_width) // 2, (height + text_height) // 2),
        cv2.FONT_HERSHEY_SIMPLEX, scale_text, MISSING_COLOR, 2, cv2.LINE_AA,
    )
    return tile


def _draw_label(tile: np.ndarray, label: str, width: int) -> None:
    height = tile.shape[0]
    scale_text = max(0.4, width / 1100)
    (text_width, text_height), baseline = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, scale_text, 1)
    padding = max(4, round(8 * scale_text))
    cv2.rectangle(
        tile, (0, 0),
        (min(width, text_width + padding * 2), min(height, text_height + baseline + padding * 2)),
        LABEL_BACKGROUND, -1,
    )
    cv2.putText(
        tile, label, (padding, padding + text_height),
        cv2.FONT_HERSHEY_SIMPLEX, scale_text, LABEL_COLOR, 1, cv2.LINE_AA,
    )
