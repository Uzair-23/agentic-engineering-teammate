from __future__ import annotations

from shared_schemas.testing import TestRunResult

from policies.test_verification import should_escalate_to_human_review


def test_dependencies_not_installed_escalates_to_human_review() -> None:
    res = TestRunResult(
        phase="relevant",
        command="python -m pytest -q -p no:cacheprovider --junitxml=/tmp/pytest-junit.xml",
        exit_code=2,
        duration_s=0.2,
        classification="environment_failure",
        environment_failure_kind="dependencies_not_installed",
        reason="Missing third-party dependency during collection: httpx",
    )
    assert should_escalate_to_human_review(res) is True


def test_code_failure_does_not_escalate_as_missing_deps() -> None:
    res = TestRunResult(
        phase="relevant",
        command="python -m pytest -q -p no:cacheprovider --junitxml=/tmp/pytest-junit.xml",
        exit_code=1,
        duration_s=0.2,
        classification="code_failure",
    )
    assert should_escalate_to_human_review(res) is False
