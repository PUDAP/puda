"""Protocol timestamps carry nanoseconds, so messages from one second differ (§4.3)."""
import re
import time
import unittest
from datetime import datetime, timezone

from puda.models import CommandResponse, CommandResponseStatus, _get_current_timestamp

FORMAT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{9}Z$")


class TimestampTests(unittest.TestCase):
    def test_nanosecond_utc_format(self) -> None:
        value = _get_current_timestamp()
        self.assertRegex(value, FORMAT)
        parsed = datetime.strptime(value[:26] + "Z", "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        self.assertLess(abs(parsed.timestamp() - time.time()), 5)

    def test_consecutive_values_differ(self) -> None:
        self.assertNotEqual(_get_current_timestamp(), _get_current_timestamp())

    def test_response_completed_at_uses_it(self) -> None:
        self.assertRegex(CommandResponse(status=CommandResponseStatus.SUCCESS).completed_at, FORMAT)


if __name__ == "__main__":
    unittest.main()
