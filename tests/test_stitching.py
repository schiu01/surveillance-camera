import unittest

import cv2
import numpy as np

from surveillance.stitching import (
    CustomLayout, CustomLayoutStitcher, FrameStitcher, StitchSource, grid_shape, tile_size,
    validate_custom_layout, validate_custom_layouts,
)


def solid_jpeg(color, width=320, height=180):
    frame = np.full((height, width, 3), color, dtype=np.uint8)
    return cv2.imencode(".jpg", frame)[1].tobytes()


class StitchingTests(unittest.TestCase):
    def test_grid_shape_for_layouts(self):
        self.assertEqual(grid_shape(1, "grid"), (1, 1))
        self.assertEqual(grid_shape(3, "grid"), (2, 2))
        self.assertEqual(grid_shape(5, "grid"), (3, 2))
        self.assertEqual(grid_shape(3, "horizontal"), (3, 1))
        self.assertEqual(grid_shape(3, "vertical"), (1, 3))
        with self.assertRaises(ValueError):
            grid_shape(0, "grid")
        with self.assertRaises(ValueError):
            grid_shape(2, "diagonal")

    def test_tiles_fit_requested_width_with_even_dimensions(self):
        width, height = tile_size(3, "horizontal", 1920)
        self.assertEqual((width, height), (640, 360))
        width, height = tile_size(7, "grid", 1000)
        self.assertLessEqual(width * 3, 1000)
        self.assertEqual(width % 2, 0)
        self.assertEqual(height % 2, 0)

    def test_places_each_camera_in_its_tile_and_marks_missing_frames(self):
        stitcher = FrameStitcher("grid", 1280)
        canvas = stitcher.compose([
            StitchSource("Red", solid_jpeg((0, 0, 255))),
            StitchSource("Green", solid_jpeg((0, 255, 0))),
            StitchSource("Offline", None),
        ])
        self.assertEqual(canvas.shape, (720, 1280, 3))
        red_center = canvas[270, 320]
        green_center = canvas[270, 960]
        self.assertGreater(red_center[2], 200)
        self.assertLess(red_center[1], 60)
        self.assertGreater(green_center[1], 200)
        self.assertLess(green_center[2], 60)
        # The offline tile and the unused fourth slot stay dark.
        self.assertLess(int(canvas[600, 960].max()), 40)

    def test_letterboxes_frames_with_a_different_aspect_ratio(self):
        stitcher = FrameStitcher("horizontal", 640)
        canvas = stitcher.compose([StitchSource("Tall", solid_jpeg((255, 255, 255), 180, 320))])
        self.assertEqual(canvas.shape, (360, 640, 3))
        self.assertGreater(int(canvas[300, 320].min()), 200)
        self.assertLess(int(canvas[300, 20].max()), 40)

    def test_reuses_decoded_tile_until_camera_frame_changes(self):
        stitcher = FrameStitcher("grid", 640)
        frame = solid_jpeg((255, 0, 0))
        stitcher.compose([StitchSource("Cam", frame)])
        first_tile = stitcher._tile_cache[0][2]
        stitcher.compose([StitchSource("Cam", frame)])
        self.assertIs(stitcher._tile_cache[0][2], first_tile)
        stitcher.compose([StitchSource("Cam", solid_jpeg((0, 0, 255)))])
        self.assertIsNot(stitcher._tile_cache[0][2], first_tile)

    def test_stitch_returns_decodable_jpeg(self):
        jpeg = FrameStitcher("vertical", 640).stitch([
            StitchSource("A", solid_jpeg((10, 20, 30))),
            StitchSource("B", solid_jpeg((30, 20, 10))),
        ])
        decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape, (720, 640, 3))


def split_jpeg(width=200, height=100):
    """Left half blue, right half red."""
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:, : width // 2] = (255, 0, 0)
    frame[:, width // 2:] = (0, 0, 255)
    return cv2.imencode(".jpg", frame)[1].tobytes()


def layout(tiles, width=400, height=200, show_labels=False):
    return validate_custom_layout(
        {"id": "test", "name": "Test", "width": width, "height": height,
         "show_labels": show_labels, "tiles": tiles},
        {"a", "b"},
    )


class CustomLayoutTests(unittest.TestCase):
    def test_validation_normalizes_and_rejects_bad_tiles(self):
        valid = layout([{"camera_id": "a", "x": 0, "y": 0, "width": 0.5, "height": 1}], width=401)
        self.assertEqual(valid["width"], 400)
        self.assertEqual(valid["tiles"][0]["crop"], [0.0, 0.0, 1.0, 1.0])
        self.assertEqual(valid["tiles"][0]["fit"], "cover")
        generated = validate_custom_layout(
            {"name": " Yard ", "width": 640, "height": 360,
             "tiles": [{"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1}]},
            {"a"},
        )
        self.assertEqual(generated["name"], "Yard")
        self.assertTrue(generated["id"])
        bad_tiles = [
            {"camera_id": "missing", "x": 0, "y": 0, "width": 1, "height": 1},
            {"camera_id": "a", "x": 0.6, "y": 0, "width": 0.5, "height": 1},
            {"camera_id": "a", "x": 0, "y": 0, "width": 0.01, "height": 1},
            {"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1, "crop": [0.5, 0, 0.5, 1]},
            {"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1, "fit": "zoom"},
            {"camera_id": "a", "x": "0", "y": 0, "width": 1, "height": 1},
        ]
        for tile in bad_tiles:
            with self.subTest(tile=tile), self.assertRaises(ValueError):
                layout([tile])
        with self.assertRaises(ValueError):
            layout([], width=400)
        with self.assertRaises(ValueError):
            layout([{"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1}], width=100)
        with self.assertRaises(ValueError):
            validate_custom_layouts([valid, valid], {"a", "b"})

    def test_places_cropped_regions_where_configured(self):
        tiles = [
            # Left canvas half shows only the blue (left) half of camera a.
            {"camera_id": "a", "x": 0, "y": 0, "width": 0.5, "height": 1, "crop": [0, 0, 0.5, 1], "fit": "stretch"},
            # Right canvas half shows only the red (right) half of camera b.
            {"camera_id": "b", "x": 0.5, "y": 0, "width": 0.5, "height": 1, "crop": [0.5, 0, 1, 1], "fit": "stretch"},
        ]
        stitcher = CustomLayoutStitcher(CustomLayout.from_dict(layout(tiles)))
        canvas = stitcher.compose({"a": StitchSource("A", split_jpeg()), "b": StitchSource("B", split_jpeg())})
        self.assertEqual(canvas.shape, (200, 400, 3))
        self.assertGreater(int(canvas[100, 100][0]), 200)  # blue
        self.assertLess(int(canvas[100, 100][2]), 60)
        self.assertGreater(int(canvas[100, 300][2]), 200)  # red
        self.assertLess(int(canvas[100, 300][0]), 60)

    def test_later_tiles_draw_on_top(self):
        red = cv2.imencode(".jpg", np.full((50, 50, 3), (0, 0, 255), np.uint8))[1].tobytes()
        blue = cv2.imencode(".jpg", np.full((50, 50, 3), (255, 0, 0), np.uint8))[1].tobytes()
        tiles = [
            {"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1, "fit": "stretch"},
            {"camera_id": "b", "x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5, "fit": "stretch"},
        ]
        canvas = CustomLayoutStitcher(CustomLayout.from_dict(layout(tiles))).compose(
            {"a": StitchSource("A", red), "b": StitchSource("B", blue)}
        )
        self.assertGreater(int(canvas[100, 200][0]), 200)  # centre is blue (on top)
        self.assertGreater(int(canvas[10, 10][2]), 200)  # corner is red

    def test_fit_modes(self):
        tall = cv2.imencode(".jpg", np.full((200, 100, 3), 255, np.uint8))[1].tobytes()
        def render(fit):
            tiles = [{"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1, "fit": fit}]
            return CustomLayoutStitcher(CustomLayout.from_dict(layout(tiles))).compose({"a": StitchSource("A", tall)})
        self.assertLess(int(render("contain")[100, 10].max()), 40)  # letterboxed sides
        self.assertGreater(int(render("cover")[100, 10].min()), 200)  # filled
        self.assertGreater(int(render("stretch")[100, 10].min()), 200)

    def test_missing_camera_renders_dark_tile(self):
        tiles = [{"camera_id": "a", "x": 0, "y": 0, "width": 1, "height": 1}]
        jpeg = CustomLayoutStitcher(CustomLayout.from_dict(layout(tiles, show_labels=True))).stitch({})
        decoded = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(decoded.shape, (200, 400, 3))
        self.assertLess(int(decoded[5, 395].max()), 40)


if __name__ == "__main__":
    unittest.main()
