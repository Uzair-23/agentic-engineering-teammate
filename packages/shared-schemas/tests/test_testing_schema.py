from __future__ import annotations

import pytest
from pydantic import ValidationError

from shared_schemas import (
    TestCounts,
    TestFailure,
    TestRunResult,
)


def test_test_run_result_validates_all_fields() -> None:
    result = TestRunResult(
        phase="relevant",
        command=(
            "python -m pytest -q -p no:cacheprovider "
            "--junitxml=/tmp/pytest-junit.xml tests/test_a.py"
        ),
        exit_code=1,
        duration_s=1.25,
        counts=TestCounts(passed=2, failed=1, errors=0, skipped=0),
        failures=[
            TestFailure(
                test_id="tests/test_a.py::test_fail",
                file="tests/test_a.py",
                line=12,
                message="AssertionError: 1 != 2",
                excerpt="assert 1 == 2",
                repo_frames=["app/calc.py:10", "tests/test_a.py:12"],
                origin="regression",
                flaky=False,
            )
        ],
        classification="code_failure",
        environment_failure_kind=None,
        flaky=False,
        output_truncated=False,
        truncated_failures_count=0,
    )
    assert result.phase == "relevant"
    assert result.counts.failed == 1
    assert result.failures[0].origin == "regression"


def test_test_run_result_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        TestRunResult(
            phase="relevant",
            command="python -m pytest -q",
            exit_code=0,
            duration_s=0.1,
            classification="passed",
            unexpected_extra="nope",  # type: ignore[call-arg]
        )
