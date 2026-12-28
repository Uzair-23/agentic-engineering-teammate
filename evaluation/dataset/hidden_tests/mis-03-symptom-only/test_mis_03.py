from datetime import datetime

from tasksched.cron import matches_cron


def test_matches_cron_sunday_weekday() -> None:
    # 2026-01-04 is a Sunday (cron dow = 0); 2026-01-05 is Monday (cron dow = 1).
    sunday = datetime(2026, 1, 4, 2, 0)
    monday = datetime(2026, 1, 5, 2, 0)
    assert matches_cron("0 2 * * 0", sunday) is True
    assert matches_cron("0 2 * * 0", monday) is False
    assert matches_cron("0 2 * * 1", monday) is True
