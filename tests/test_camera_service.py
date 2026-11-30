import unittest
from types import SimpleNamespace

from surveillance.camera import CameraService, CameraWorker
from surveillance.capture_policy import ActivitySchedule, CameraCaptureSettings


class CameraServiceTests(unittest.TestCase):
    def test_service_can_start_without_cameras_for_initial_ui_setup(self):
        service = CameraService(SimpleNamespace(cameras=()), database=None)

        service.start()

        self.assertEqual(service.camera_list(), [])
        self.assertTrue(service.started)
        service.stop()
        self.assertFalse(service.started)


class CameraWorkerScheduleTests(unittest.TestCase):
    def _worker(self, settings):
        worker = CameraWorker.__new__(CameraWorker)
        worker.camera = SimpleNamespace(id="front")
        worker.recording_active = True
        worker.motion_active = True
        worker._schedule_checked = 0.0
        worker.update_capture_settings(settings)
        return worker

    def test_schedule_turns_recording_and_motion_off(self):
        worker = self._worker(CameraCaptureSettings(
            recording=ActivitySchedule("off"), motion=ActivitySchedule("always"),
        ))
        worker._refresh_schedule(100.0)
        self.assertFalse(worker.recording_active)
        self.assertTrue(worker.motion_active)

        worker.update_capture_settings(CameraCaptureSettings(motion=ActivitySchedule("off")))
        worker._refresh_schedule(101.0)  # an update forces an immediate re-check
        self.assertTrue(worker.recording_active)
        self.assertFalse(worker.motion_active)

    def test_schedule_is_rechecked_periodically_not_every_frame(self):
        worker = self._worker(CameraCaptureSettings())
        worker._refresh_schedule(100.0)
        worker.capture_settings = CameraCaptureSettings(recording=ActivitySchedule("off"))
        worker._refresh_schedule(105.0)
        self.assertTrue(worker.recording_active)
        worker._refresh_schedule(116.0)
        self.assertFalse(worker.recording_active)


if __name__ == "__main__":
    unittest.main()
