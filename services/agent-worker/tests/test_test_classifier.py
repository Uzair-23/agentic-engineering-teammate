from __future__ import annotations

import pytest
from shared_schemas.testing import TestCounts, TestFailure

from policies.test_classifier import (
    apply_flaky_rerun,
    classify_test_run,
    compare_with_baseline,
)
from tools.sandbox_client import RunTestsClientResult


def _make_raw(
    *,
    exit_code: int,
    stdout: str = "",
    stderr: str = "",
    oom_killed: bool = False,
    timed_out: bool = False,
    counts: TestCounts | None = None,
    failures: list[TestFailure] | None = None,
) -> RunTestsClientResult:
    return RunTestsClientResult(
        command="python -m pytest -q -p no:cacheprovider --junitxml=/tmp/pytest-junit.xml",
        argv=["python", "-m", "pytest", "-q"],
        exit_code=exit_code,
        duration_s=0.42,
        oom_killed=oom_killed,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        counts=counts or TestCounts(),
        failures=failures or [],
    )


@pytest.mark.parametrize(
    ("name", "raw", "repo_pkgs", "changed_files", "dep_enabled", "expected_cls", "expected_env"),
    [
        (
            "exit_0_passed",
            _make_raw(exit_code=0, counts=TestCounts(passed=4)),
            (),
            (),
            False,
            "passed",
            None,
        ),
        (
            "exit_1_code_failure",
            _make_raw(
                exit_code=1,
                counts=TestCounts(passed=1, failed=1),
                failures=[
                    TestFailure(
                        test_id="tests/test_a.py::test_x",
                        message="AssertionError",
                        excerpt="assert 1 == 2",
                    )
                ],
            ),
            (),
            (),
            False,
            "code_failure",
            None,
        ),
        (
            "exit_2_conftest_error",
            _make_raw(
                exit_code=2,
                stderr="ERROR collecting tests/conftest.py\nSyntaxError: invalid syntax",
            ),
            (),
            (),
            False,
            "collection_error",
            None,
        ),
        (
            "exit_2_third_party_missing_flag_off",
            _make_raw(
                exit_code=2,
                stdout=(
                    "ERROR collecting tests/test_api.py\n"
                    "ModuleNotFoundError: No module named 'httpx'"
                ),
            ),
            ("myapp",),
            ("myapp/routes.py",),
            False,
            "environment_failure",
            "dependencies_not_installed",
        ),
        (
            "exit_2_third_party_missing_flag_on",
            _make_raw(
                exit_code=2,
                stdout=(
                    "ERROR collecting tests/test_api.py\n"
                    "ModuleNotFoundError: No module named 'pydantic'"
                ),
            ),
            ("myapp",),
            ("myapp/routes.py",),
            True,
            "environment_failure",
            "missing_third_party_dependency",
        ),
        (
            "exit_2_repo_package_missing_is_code_failure",
            _make_raw(
                exit_code=2,
                stdout=(
                    "ERROR collecting tests/test_api.py\n"
                    "ModuleNotFoundError: No module named 'myapp.helpers'"
                ),
            ),
            ("myapp",),
            ("myapp/routes.py",),
            False,
            "code_failure",
            None,
        ),
        (
            "exit_2_changed_file_import_error_is_code_failure",
            _make_raw(
                exit_code=2,
                stdout="ImportError: cannot import name 'foo' from 'new_mod'",
            ),
            ("myapp",),
            ("src/new_mod.py",),
            False,
            "code_failure",
            None,
        ),
        (
            "exit_3_internal_error",
            _make_raw(exit_code=3, stderr="INTERNALERROR> KeyError"),
            (),
            (),
            False,
            "internal_error",
            None,
        ),
        (
            "exit_4_usage_error",
            _make_raw(exit_code=4, stderr="ERROR: unrecognized arguments: --bogus"),
            (),
            (),
            False,
            "usage_error",
            None,
        ),
        (
            "exit_5_no_tests",
            _make_raw(exit_code=5, stdout="no tests ran in 0.01s"),
            (),
            (),
            False,
            "no_tests",
            None,
        ),
        (
            "timeout_overrides_exit_code",
            _make_raw(exit_code=124, timed_out=True),
            (),
            (),
            False,
            "timeout",
            "sandbox_timeout",
        ),
        (
            "oom_overrides_exit_code",
            _make_raw(exit_code=137, oom_killed=True),
            (),
            (),
            False,
            "oom",
            "sandbox_oom",
        ),
    ],
)
def test_classify_test_run_table(
    name: str,
    raw: RunTestsClientResult,
    repo_pkgs: tuple[str, ...],
    changed_files: tuple[str, ...],
    dep_enabled: bool,
    expected_cls: str,
    expected_env: str | None,
) -> None:
    res = classify_test_run(
        raw,
        phase="relevant",
        repo_top_level_packages=repo_pkgs,
        changed_files=changed_files,
        dependency_install_enabled=dep_enabled,
    )
    assert res.classification == expected_cls, name
    assert res.environment_failure_kind == expected_env, name
    if expected_cls == "collection_error":
        assert res.reason is not None and "conftest" in res.reason.lower()


def test_apply_flaky_rerun_marks_passing_test_flaky() -> None:
    initial = classify_test_run(
        _make_raw(
            exit_code=1,
            counts=TestCounts(passed=1, failed=1),
            failures=[TestFailure(test_id="tests/test_flaky.py::test_timing", message="boom")],
        ),
        phase="relevant",
    )
    rerun = classify_test_run(
        _make_raw(exit_code=0, counts=TestCounts(passed=1)),
        phase="rerun",
    )
    merged = apply_flaky_rerun(initial, rerun)
    assert merged.flaky is True
    assert merged.classification == "passed"
    assert merged.failures[0].flaky is True


def test_compare_with_baseline_labels_pre_existing_regression_and_new() -> None:
    baseline = classify_test_run(
        _make_raw(
            exit_code=1,
            counts=TestCounts(passed=1, failed=1),
            failures=[TestFailure(test_id="tests/test_old.py::test_already_broken")],
        ),
        phase="baseline",
    )
    current = classify_test_run(
        _make_raw(
            exit_code=1,
            counts=TestCounts(failed=3),
            failures=[
                TestFailure(test_id="tests/test_old.py::test_already_broken"),
                TestFailure(test_id="tests/test_old.py::test_now_broken"),
                TestFailure(
                    test_id="tests/test_new.py::test_added",
                    file="tests/test_new.py",
                ),
            ],
        ),
        phase="relevant",
    )
    labeled = compare_with_baseline(
        current,
        baseline,
        created_test_files=("tests/test_new.py",),
    )
    origins = {f.test_id: f.origin for f in labeled.failures}
    assert origins["tests/test_old.py::test_already_broken"] == "pre_existing"
    assert origins["tests/test_old.py::test_now_broken"] == "regression"
    assert origins["tests/test_new.py::test_added"] == "new_test_failure"
