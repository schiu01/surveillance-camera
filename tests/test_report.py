import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from surveillance.database import EventDatabase
from surveillance.report import generate_report
from surveillance.time_utils import server_timezone_name


class DailyReportTests(unittest.TestCase):
    def test_writes_analytics_snapshot_as_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = EventDatabase(root / "events.sqlite3")
            output_path = root / "reports" / "analytics.json"
            snapshot_day = (
                datetime.now().astimezone().date() - timedelta(days=1)
            ).isoformat()

            report = generate_report(database, output_path, snapshot_day)
            trend_report = database.analytics_report(days=7)

            self.assertTrue(output_path.is_file())
            self.assertEqual(json.loads(output_path.read_text()), report)
            self.assertEqual(report["videos"], 0)
            self.assertEqual(report["timezone"], server_timezone_name())
            self.assertEqual(report["daily_snapshot_date"], snapshot_day)
            self.assertEqual(trend_report["busiest_weekdays"], [])
            self.assertEqual(trend_report["observed_days"], 1)
            reported_day = next(
                item for item in trend_report["daily"] if item["date"] == snapshot_day
            )
            self.assertEqual(reported_day["videos"], 0)
            self.assertEqual(reported_day["data_available"], True)


if __name__ == "__main__":
    unittest.main()
