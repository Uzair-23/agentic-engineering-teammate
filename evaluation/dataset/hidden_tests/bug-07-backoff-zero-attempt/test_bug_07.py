import pytest
from tasksched.backoff import compute_backoff


def test_compute_backoff_rejects_non_positive_attempt() -> None:
    with pytest.raises(ValueError):
        compute_backoff(0)
    with pytest.raises(ValueError):
        compute_backoff(-2)
