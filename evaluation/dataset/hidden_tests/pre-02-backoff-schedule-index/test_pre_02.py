from tasksched.backoff import compute_backoff_schedule


def test_compute_backoff_schedule_one_indexed() -> None:
    assert compute_backoff_schedule(3, base_seconds=1.0, max_seconds=10.0) == [1.0, 2.0, 4.0]
