from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from shared_schemas import (
    ImplementationPlan,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
)
from shared_schemas.review import (
    ReviewReport,
    ReviewRisk,
    TestCoverageAssessment,
)
from shared_schemas.testing import TestCounts, TestFailure, TestRunResult

from core.config import WorkerSettings
from llm import InMemoryDailyQuotaStore, LLMResponse, LLMRouter, LLMUsage
from llm.base import LLMProvider, LLMRequest
from policies.repair_policy import compute_failure_signature, decide_repair_action
from policies.review_policy import (
    compute_deterministic_prechecks,
    compute_final_outcome,
    trim_diff_for_budget,
    verify_review_report,
)
from tools.sandbox_client import DiffFileEntry, GitDiffResult


def _failure(
    test_id: str = "tests/test_a.py::test_1",
    *,
    file: str = "tests/test_a.py",
    msg: str = "AssertionError",
    origin: str = "regression",
    flaky: bool = False,
    frames: list[str] | None = None,
) -> TestFailure:
    return TestFailure(
        test_id=test_id,
        file=file,
        line=10,
        message=msg,
        excerpt="assert False",
        repo_frames=frames if frames is not None else ["app/calc.py:5", f"{file}:10"],
        origin=origin,  # type: ignore[arg-type]
        flaky=flaky,
    )


def _run_res(
    *,
    classification: str = "code_failure",
    env_kind: str | None = None,
    flaky: bool = False,
    failures: list[TestFailure] | None = None,
    phase: str = "relevant",
) -> TestRunResult:
    return TestRunResult(
        phase=phase,  # type: ignore[arg-type]
        command="python -m pytest -q",
        exit_code=0 if classification == "passed" else 1,
        duration_s=0.1,
        counts=TestCounts(
            passed=1 if classification == "passed" else 0, failed=len(failures or [])
        ),
        failures=failures or [],
        classification=classification,  # type: ignore[arg-type]
        environment_failure_kind=env_kind,  # type: ignore[arg-type]
        flaky=flaky,
    )


@pytest.mark.parametrize(
    ("name", "kwargs", "expected_action", "expected_reason"),
    [
        (
            "passed_proceeds",
            {"test_result": _run_res(classification="passed")},
            "proceed_to_review",
            None,
        ),
        (
            "flaky_only_proceeds",
            {"test_result": _run_res(classification="passed", flaky=True)},
            "proceed_to_review",
            "flaky_only",
        ),
        (
            "pre_existing_only_proceeds",
            {
                "test_result": _run_res(
                    classification="code_failure",
                    failures=[_failure(origin="pre_existing")],
                )
            },
            "proceed_to_review",
            "pre_existing_only",
        ),
        (
            "env_failure_human_review",
            {
                "test_result": _run_res(
                    classification="environment_failure",
                    env_kind="dependencies_not_installed",
                )
            },
            "human_review",
            "DEPENDENCIES_NOT_INSTALLED",
        ),
        (
            "timeout_human_review",
            {"test_result": _run_res(classification="timeout", env_kind="sandbox_timeout")},
            "human_review",
            "SANDBOX_TIMEOUT",
        ),
        (
            "attempts_exhausted",
            {
                "test_result": _run_res(failures=[_failure()]),
                "repair_attempts": 2,
                "max_attempts": 2,
            },
            "human_review",
            "REPAIR_LIMIT_EXCEEDED",
        ),
        (
            "budget_exhausted",
            {
                "test_result": _run_res(failures=[_failure()]),
                "budget_remaining": 100,
            },
            "human_review",
            "BUDGET_EXHAUSTED",
        ),
        (
            "no_progress",
            {
                "test_result": _run_res(failures=[_failure()]),
                "repair_attempts": 1,
                "previous_failure_signature": compute_failure_signature([_failure()]),
                "previous_failure_count": 1,
            },
            "human_review",
            "REPAIR_NO_PROGRESS",
        ),
        (
            "regression_worse",
            {
                "test_result": _run_res(
                    failures=[_failure("tests/test_a.py::t1"), _failure("tests/test_a.py::t2")]
                ),
                "repair_attempts": 1,
                "previous_failure_count": 1,
            },
            "human_review",
            "REPAIR_REGRESSION_WORSE",
        ),
        (
            "out_of_scope_innermost_frame",
            {
                "test_result": _run_res(
                    failures=[_failure(frames=["app/other_unapproved.py:12", "tests/test_a.py:10"])]
                ),
            },
            "human_review",
            "REPAIR_OUT_OF_SCOPE",
        ),
        (
            "in_scope_regression_repairs",
            {
                "test_result": _run_res(failures=[_failure(origin="regression")]),
            },
            "repair",
            None,
        ),
        (
            "in_scope_new_test_failure_repairs",
            {
                "test_result": _run_res(failures=[_failure(origin="new_test_failure")]),
            },
            "repair",
            None,
        ),
    ],
)
def test_decide_repair_action_exhaustive(
    name: str,
    kwargs: dict[str, Any],
    expected_action: str,
    expected_reason: str | None,
) -> None:
    decision = decide_repair_action(
        approved_scope={"app/calc.py", "tests/test_a.py"},
        repair_attempts=kwargs.pop("repair_attempts", 0),
        **kwargs,
    )
    assert decision.action == expected_action, name
    assert decision.reason == expected_reason, name


def test_review_prechecks_verify_and_final_outcome() -> None:
    plan = ImplementationPlan(
        objective="Fix calc",
        summary="Fix calc",
        steps=[PlanStep(id="s1", type="modify", description="Fix", files=["app/calc.py"])],
        files_to_change=[PlanFileChange(path="app/calc.py", change="modify", reason="fix")],
        tests=[PlanTest(path="tests/test_calc.py", action="update", description="test")],
        test_commands=["pytest tests/test_calc.py"],
        risks=[PlanRisk(description="low", mitigation="tests")],
        assumptions=[],
    )
    diff = GitDiffResult(
        base_sha="a" * 40,
        branch_name="agent/1",
        files_changed=2,
        insertions=3,
        deletions=1,
        files=[
            DiffFileEntry(path="app/calc.py", insertions=2, deletions=1),
            DiffFileEntry(path="pyproject.toml", insertions=1, deletions=0),
        ],
        diff_text=(
            "diff --git a/app/calc.py b/app/calc.py\n"
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,3 @@\n"
            "+def add(a, b):\n"
            "+    return a + b\n"
            "diff --git a/pyproject.toml b/pyproject.toml\n"
            "+++ b/pyproject.toml\n"
            "@@ -1,1 +1,2 @@\n"
            "+httpx>=0.27\n"
        ),
    )
    pre = compute_deterministic_prechecks(diff, approved_plan=plan)
    assert pre.files_outside_plan_scope == ["pyproject.toml"]
    assert pre.ci_docker_manifest_changes == ["pyproject.toml"]
    assert len(pre.new_dependencies_added) == 1
    assert pre.source_without_test_changes is True

    raw_report = ReviewReport(
        matches_plan=True,
        correctness_risks=[
            ReviewRisk(
                description="Real risk",
                severity="high",
                file="app/calc.py",
                line_range="1-2",
            ),
            ReviewRisk(
                description="Hallucinated line",
                severity="high",
                file="app/nonexistent.py",
                line_range="99-100",
            ),
        ],
        test_coverage=TestCoverageAssessment(
            covers_reported_behavior="yes",
            cited_tests=["tests/not_in_run.py::test_fake"],
            reasoning="Claims yes without valid cite",
        ),
        summary="Summary",
    )
    verified = verify_review_report(
        raw_report,
        diff_text=diff.diff_text,
        diff_files=["app/calc.py", "pyproject.toml"],
        known_test_ids={"tests/test_calc.py::test_add"},
    )
    assert verified.correctness_risks[0].verified is True
    assert verified.correctness_risks[1].verified is False
    assert verified.test_coverage.covers_reported_behavior == "unclear"

    outcome, reasons = compute_final_outcome(
        relevant_result=_run_res(classification="passed"),
        broad_result=_run_res(classification="passed", phase="broad"),
        review_report=verified,
        pre_checks=pre,
    )
    assert outcome == "needs_human_review"
    assert "OUT_OF_SCOPE_CHANGES" in reasons
    assert "HIGH_SEVERITY_FINDING" in reasons

    trimmed, was_trimmed = trim_diff_for_budget("a\n" * 100, max_chars=80)
    assert was_trimmed is True
    assert "review_incomplete=true" in trimmed


@pytest.mark.asyncio
async def test_router_uses_llm_review_model_with_per_model_quota_key(tmp_path: Path) -> None:
    class _SpyProvider(LLMProvider):
        def __init__(self, model_name: str) -> None:
            self.model_name = model_name
            self.calls = 0

        async def generate(self, request: LLMRequest) -> LLMResponse:
            self.calls += 1
            return LLMResponse(
                provider="groq",
                model=self.model_name,
                text="{}",
                latency_ms=1.0,
                parsed=ReviewReport(
                    matches_plan=True,
                    test_coverage=TestCoverageAssessment(
                        covers_reported_behavior="yes",
                        cited_tests=["tests/test_a.py::test_1"],
                        reasoning="ok",
                    ),
                    summary="ok",
                ),
                usage=LLMUsage(input_tokens=10, output_tokens=10, total_tokens=20),
            )

    settings = WorkerSettings(
        GROQ_API_KEY=SecretStr("gsk_test_12345"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=30,
        LLM_PRIMARY_RPD=1000,
        LLM_PRIMARY_TPM=8000,
        LLM_PRIMARY_TPD=200000,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=1000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-20b",
        LLM_FALLBACK_ENABLED=False,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=1000,
        LLM_REVIEW_MODEL="qwen/qwen3-32b",
        TASK_TOKEN_BUDGET=60000,
        LLM_REQUEST_TIMEOUT_SECONDS=30.0,
        CHECKOUT_WORKSPACE_ROOT=tmp_path,
    )
    primary = _SpyProvider("openai/gpt-oss-120b")
    review_prov = _SpyProvider("qwen/qwen3-32b")
    quota_store = InMemoryDailyQuotaStore()
    logged_models: list[str] = []

    router = LLMRouter(
        settings,
        primary_provider=primary,
        review_provider=review_prov,
        daily_quota_store=quota_store,
        on_llm_call=lambda payload: logged_models.append(str(payload["model"])),
    )
    assert router._review_config is not None
    assert router._review_config.quota_key == "groq:qwen/qwen3-32b"
    assert router._primary_config.quota_key == "groq:openai/gpt-oss-120b"

    await router.generate(
        LLMRequest(
            task_id="t1",
            run_id="r1",
            node="review",
            system_message="sys",
            user_message="usr",
            response_schema=ReviewReport,
        )
    )
    assert review_prov.calls == 1
    assert primary.calls == 0
    assert logged_models == ["qwen/qwen3-32b"]
