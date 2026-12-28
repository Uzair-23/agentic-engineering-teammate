from tasksched.validator import validate_schedule_config


def test_validate_schedule_config_rejects_bool_and_nonpositive_timeout() -> None:
    assert validate_schedule_config({"name": "job", "cron": "* * * * *", "timeout_seconds": True})
    assert validate_schedule_config({"name": "job", "cron": "* * * * *", "timeout_seconds": 0})
    assert (
        validate_schedule_config({"name": "job", "cron": "* * * * *", "timeout_seconds": 15}) == []
    )
