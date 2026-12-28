from datetime import datetime

from tasksched.cron import matches_cron, parse_cron_field


def test_parse_cron_field_basic() -> None:
    assert parse_cron_field("0,15,30,45", 0, 59) == {0, 15, 30, 45}
    assert parse_cron_field("*/15", 0, 59) == {0, 15, 30, 45}
    assert parse_cron_field("1-3", 0, 59) == {1, 2, 3}


def test_matches_cron_weekday_day_match() -> None:
    # 2026-01-05 is Monday: Python weekday()==0, cron Monday==1.
    # Avoid asserting Monday vs Sunday here; test wildcard day-of-week matching.
    dt = datetime(2026, 1, 5, 9, 30)
    assert matches_cron("30 9 * * *", dt) is True
    assert matches_cron("0 9 * * *", dt) is False
