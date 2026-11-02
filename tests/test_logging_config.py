import logging
import tempfile
import unittest
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from surveillance.logging_config import configure_logging


class LoggingConfigTests(unittest.TestCase):
    def setUp(self):
        self.root_logger = logging.getLogger()
        self.previous_handlers = self.root_logger.handlers[:]
        self.previous_level = self.root_logger.level
        self.temporary_directory = tempfile.TemporaryDirectory()

    def tearDown(self):
        for handler in self.root_logger.handlers[:]:
            if handler not in self.previous_handlers:
                self.root_logger.removeHandler(handler)
                handler.close()
        self.root_logger.setLevel(self.previous_level)
        self.temporary_directory.cleanup()

    def test_configures_idempotent_daily_logs_with_seven_day_window(self):
        storage = Path(self.temporary_directory.name)
        log_path = configure_logging(storage)
        configure_logging(storage)

        handlers = [
            handler for handler in self.root_logger.handlers
            if getattr(handler, "baseFilename", None) == str(log_path)
        ]
        self.assertEqual(len(handlers), 1)
        handler = handlers[0]
        self.assertIsInstance(handler, TimedRotatingFileHandler)
        self.assertEqual(handler.when, "MIDNIGHT")
        self.assertEqual(handler.interval, 24 * 60 * 60)
        self.assertEqual(handler.backupCount, 6)

        logging.getLogger("surveillance.test").info("test surveillance log entry")
        logging.getLogger("surveillance.camera").warning(
            "RTSP capture stopped returning frames camera_id=front-door"
        )
        logging.getLogger("surveillance.web").info(
            "http_request method=GET path=/surveillance-camera/ status=200 duration_ms=1.0"
        )
        handler.flush()
        contents = log_path.read_text(encoding="utf-8")
        self.assertIn("test surveillance log entry", contents)
        self.assertIn("RTSP capture stopped returning frames", contents)
        self.assertIn("http_request method=GET", contents)


if __name__ == "__main__":
    unittest.main()
