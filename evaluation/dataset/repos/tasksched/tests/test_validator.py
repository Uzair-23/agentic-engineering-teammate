from tasksched.auth_config import validate_webhook_secret_format
from tasksched.validator import validate_schedule_config


def test_validate_schedule_config_valid() -> None:
    errors = validate_schedule_config(
        {"name": "nightly-sync", "cron": "0 2 * * *", "max_retries": 3, "timeout_seconds": 60}
    )
    assert errors == []


def test_validate_webhook_secret_format() -> None:
    assert validate_webhook_secret_format("placeholder-16-chars") is True
    assert validate_webhook_secret_format("short") is False
