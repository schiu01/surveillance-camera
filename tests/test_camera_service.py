import unittest
from types import SimpleNamespace

from surveillance.camera import CameraService


class CameraServiceTests(unittest.TestCase):
    def test_service_can_start_without_cameras_for_initial_ui_setup(self):
        service = CameraService(SimpleNamespace(cameras=()), database=None)

        service.start()

        self.assertEqual(service.camera_list(), [])
        self.assertTrue(service.started)
        service.stop()
        self.assertFalse(service.started)


if __name__ == "__main__":
    unittest.main()
