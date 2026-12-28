from tasksched.window import is_within_quiet_hours


def test_quiet_hours_overnight_wrap() -> None:
    assert is_within_quiet_hours(23, 22, 6) is True
    assert is_within_quiet_hours(0, 22, 6) is True
    assert is_within_quiet_hours(5, 22, 6) is True
    assert is_within_quiet_hours(6, 22, 6) is False
    assert is_within_quiet_hours(12, 22, 6) is False
