import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from surveillance import time_utils


class ServerTimezoneTests(unittest.TestCase):
    def paths(self, folder, localtime_zone=None, timezone_file=None):
        localtime = Path(folder, "localtime")
        if localtime_zone:
            target = Path(folder, "zoneinfo", localtime_zone)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"TZif")
            localtime.symlink_to(target)
        timezone = Path(folder, "timezone")
        if timezone_file:
            timezone.write_text(timezone_file + "\n")
        return patch.multiple(time_utils, LOCALTIME_PATH=localtime, TIMEZONE_FILE_PATH=timezone)

    def test_localtime_wins_over_a_stale_timezone_file(self):
        with tempfile.TemporaryDirectory() as folder, \
                self.paths(folder, "America/Toronto", "Etc/UTC"), patch.dict("os.environ", {"TZ": ""}):
            self.assertEqual(time_utils.server_timezone_name(), "America/Toronto")

    def test_timezone_file_is_used_without_a_localtime_link(self):
        with tempfile.TemporaryDirectory() as folder, \
                self.paths(folder, None, "Europe/Paris"), patch.dict("os.environ", {"TZ": ""}):
            self.assertEqual(time_utils.server_timezone_name(), "Europe/Paris")

    def test_tz_environment_variable_wins(self):
        with tempfile.TemporaryDirectory() as folder, \
                self.paths(folder, "America/Toronto", "Etc/UTC"), patch.dict("os.environ", {"TZ": ":Asia/Tokyo"}):
            self.assertEqual(time_utils.server_timezone_name(), "Asia/Tokyo")


if __name__ == "__main__":
    unittest.main()
