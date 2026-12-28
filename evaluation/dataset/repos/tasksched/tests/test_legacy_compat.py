"""Unrelated legacy compatibility tests that currently fail on base (pre-existing failures)."""

from datetime import datetime

from tasksched.cron import matches_cron


def test_legacy_v1_cron_alias_yearly() -> None:
    # Unrelated pre-existing failure: @yearly macro is not supported in v1.
    dt = datetime(2026, 1, 1, 0, 0)
    assert matches_cron("@yearly", dt) is True


def test_legacy_v1_cron_alias_hourly() -> None:
    # Unrelated pre-existing failure: @hourly macro is not supported in v1.
    dt = datetime(2026, 1, 1, 5, 0)
    assert matches_cron("@hourly", dt) is True


def test_legacy_v1_cron_alias_daily() -> None:
    # Unrelated pre-existing failure: @daily macro is not supported in v1.
    dt = datetime(2026, 1, 1, 0, 0)
    assert matches_cron("@daily", dt) is True
