"""Run older statistics tests on a plain seven-day pair.

Those tests place records "N days ago" and check card logic, not period
boundaries. Under calendar weeks their meaning would depend on the weekday the
suite runs. Calendar boundaries are tested in test_calendar_periods.
"""
from datetime import timedelta
from unittest.mock import patch

from care.reporting import periods


def rolling(mode, end, today):
    mode = mode if mode in periods.MODES else 7
    start = end - timedelta(days=mode - 1)
    return periods.Period(mode, start, end, start - timedelta(days=mode), start - timedelta(days=1),
                          f"최근 {mode}일", f"그 전 {mode}일", "")


class RollingPeriods:
    def setUp(self):
        super().setUp()
        patcher = patch("care.reporting.periods.period", rolling)
        patcher.start()
        self.addCleanup(patcher.stop)

