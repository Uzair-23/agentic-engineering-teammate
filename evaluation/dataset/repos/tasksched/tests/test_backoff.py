from tasksched.backoff import compute_backoff


def test_compute_backoff_positive_attempts() -> None:
    assert compute_backoff(1, base_seconds=2.0, max_seconds=30.0) == 2.0
    assert compute_backoff(2, base_seconds=2.0, max_seconds=30.0) == 4.0
    assert compute_backoff(3, base_seconds=2.0, max_seconds=30.0) == 8.0
