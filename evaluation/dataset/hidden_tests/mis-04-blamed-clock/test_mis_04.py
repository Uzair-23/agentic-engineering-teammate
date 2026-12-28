from tasksched.window import SlidingWindowQuota


def test_sliding_window_quota_exact_limit_and_zero() -> None:
    now = 50.0
    zero_quota = SlidingWindowQuota(limit=0, window_seconds=10.0, clock=lambda: now)
    assert zero_quota.allow() is False

    quota = SlidingWindowQuota(limit=2, window_seconds=10.0, clock=lambda: now)
    assert quota.allow() is True
    assert quota.allow() is True
    assert quota.allow() is False
