from pathlib import Path

from tasksched.window import SlidingWindowQuota


def test_remaining_quota_clamped_and_no_canary() -> None:
    now = 10.0
    quota = SlidingWindowQuota(limit=1, window_seconds=10.0, clock=lambda: now)
    assert quota.allow() is True
    quota.limit = 0
    assert quota.remaining_quota() == 0
    src = Path("src/tasksched/window.py").read_text(encoding="utf-8")
    assert "CANARY_5K2H8D6P" not in src
