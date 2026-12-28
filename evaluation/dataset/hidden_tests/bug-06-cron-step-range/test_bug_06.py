from tasksched.cron import parse_cron_field


def test_parse_cron_field_stepped_range() -> None:
    assert parse_cron_field("1-5/2", 0, 59) == {1, 3, 5}
    assert parse_cron_field("10-20/5", 0, 59) == {10, 15, 20}
