from tasksched.cron import parse_dow_field


def test_parse_dow_field_normalizes_sunday_seven() -> None:
    assert parse_dow_field("7") == {0}
    assert parse_dow_field("0,5,7") == {0, 5}
