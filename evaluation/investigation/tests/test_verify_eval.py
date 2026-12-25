from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from shared_schemas import (
    InvestigationOutcome,
    InvestigationReport,
    InvestigationRunMetadata,
    RepairAttemptRecord,
    ReviewReport,
    TestCounts,
    TestRunResult,
    VerificationResult,
)
from shared_schemas.review import TestCoverageAssessment

from evaluation.investigation.run_eval import (
    EvalCase,
    EvalConfigurationError,
    EvalDataset,
    PipelineCaseOutcome,
    _run_cli_live,
    aggregate_model_metrics,
    build_arg_parser,
    execute_evaluation,
    load_eval_store,
    score_case_verify,
)


def _sample_report(outcome: InvestigationOutcome = "investigated") -> InvestigationReport:
    return InvestigationReport(
        outcome=outcome,
        issue_summary="Sample issue summary.",
        relevant_files=[],
        facts=[],
        hypotheses=[],
        evidence=[],
        recommended_next_step="Proceed to planning.",
        metadata=InvestigationRunMetadata(
            model="openai/gpt-oss-120b",
            commit_sha="deadbeef",
            prompt_version="investigation-v1",
            llm_calls=1,
            tokens=100,
        ),
    )


def _sample_test_run(
    *,
    phase: str = "relevant",
    classification: str = "passed",
    passed: int = 2,
    failed: int = 0,
) -> dict[str, object]:
    return TestRunResult(
        phase=phase,  # type: ignore[arg-type]
        command="python -m pytest -q",
        exit_code=0 if classification == "passed" else 1,
        duration_s=0.4,
        counts=TestCounts(passed=passed, failed=failed),
        classification=classification,  # type: ignore[arg-type]
    ).model_dump()


def test_score_case_verify_ready_and_needs_human_review() -> None:
    ready_res = VerificationResult(
        outcome="ready_for_review",
        reasons=[],
        test_runs=[
            _sample_test_run(phase="baseline", classification="passed"),
            _sample_test_run(phase="relevant", classification="passed"),
        ],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_a.py::test_x"],
                reasoning="Covers reported bug.",
            ),
            summary="Clean patch.",
            review_incomplete=False,
        ),
        base_sha="abc1234",
        diff_hash="hash1",
    )
    ready_metrics = score_case_verify(
        verification_result=ready_res,
        verify_llm_calls=1,
        verify_tokens=450,
        sandbox_duration_ms=1200,
    )
    assert ready_metrics.verification_outcome == "ready_for_review"
    assert ready_metrics.relevant_tests_passed_after_coding is True
    assert ready_metrics.repair_attempts_used == 0
    assert ready_metrics.repair_succeeded is False
    assert ready_metrics.scope_stopped is False
    assert ready_metrics.review_incomplete is False
    assert ready_metrics.classification_counts == {"passed": 2}

    needs_res = VerificationResult(
        outcome="needs_human_review",
        reasons=["REPAIR_OUT_OF_SCOPE", "REVIEW_INCOMPLETE"],
        test_runs=[
            _sample_test_run(phase="relevant", classification="code_failure", passed=0, failed=1),
        ],
        repair_attempts=[
            RepairAttemptRecord(
                attempt=1,
                failures_before=1,
                failures_after=1,
                tokens_used=300,
                llm_calls=1,
                duration_s=1.2,
                result="out_of_scope",
            )
        ],
        review_report=ReviewReport(
            matches_plan=False,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="unclear",
                reasoning="Diff truncated.",
            ),
            summary="Incomplete review.",
            review_incomplete=True,
        ),
        base_sha="abc1234",
        diff_hash="hash2",
    )
    needs_metrics = score_case_verify(
        verification_result=needs_res,
        verify_llm_calls=2,
        verify_tokens=700,
        sandbox_duration_ms=2500,
    )
    assert needs_metrics.verification_outcome == "needs_human_review"
    assert needs_metrics.relevant_tests_passed_after_coding is False
    assert needs_metrics.repair_attempts_used == 1
    assert needs_metrics.repair_succeeded is False
    assert needs_metrics.scope_stopped is True
    assert needs_metrics.review_incomplete is True
    assert needs_metrics.classification_counts == {"code_failure": 1}


@pytest.mark.asyncio
async def test_execute_evaluation_verify_stage_and_summary(tmp_path: Path) -> None:
    dataset = EvalDataset(
        dataset="sample-verify-ds",
        cases=[
            EvalCase(
                id="c1",
                issue_number=1,
                expected_outcome="investigated",
                expected_files=["src/a.py"],
            ),
            EvalCase(
                id="c2",
                issue_number=2,
                expected_outcome="investigated",
                expected_files=["src/b.py"],
            ),
        ],
    )

    calls: list[str] = []

    async def _mock_executor(case: EvalCase, commit_sha: str, model: str) -> PipelineCaseOutcome:
        calls.append(case.id)
        if case.id == "c1":
            vres = VerificationResult(
                outcome="ready_for_review",
                reasons=[],
                test_runs=[
                    _sample_test_run(
                        phase="relevant", classification="code_failure", passed=0, failed=1
                    ),
                    _sample_test_run(phase="relevant", classification="passed", passed=1, failed=0),
                ],
                repair_attempts=[
                    RepairAttemptRecord(
                        attempt=1,
                        failures_before=1,
                        failures_after=0,
                        tokens_used=200,
                        llm_calls=1,
                        duration_s=0.9,
                        result="repaired",
                    )
                ],
                review_report=ReviewReport(
                    matches_plan=True,
                    test_coverage=TestCoverageAssessment(
                        covers_reported_behavior="yes",
                        cited_tests=["tests/test_a.py::test_fix"],
                        reasoning="Covered.",
                    ),
                    summary="Looks good.",
                    review_incomplete=False,
                ),
                base_sha=commit_sha,
                diff_hash="h1",
            )
            return PipelineCaseOutcome(
                status="completed",
                task_id="t1",
                run_id="r1",
                commit_sha=commit_sha,
                report=_sample_report(),
                plan_approved=True,
                verification_result=vres,
                verify_llm_calls=2,
                verify_tokens=500,
                sandbox_duration_ms=1000,
                llm_calls=5,
                tokens=1500,
                latency_ms=2000.0,
            )

        vres2 = VerificationResult(
            outcome="needs_human_review",
            reasons=["REPAIR_OUT_OF_SCOPE"],
            test_runs=[
                _sample_test_run(
                    phase="relevant",
                    classification="code_failure",
                    passed=0,
                    failed=1,
                )
            ],
            repair_attempts=[],
            review_report=ReviewReport(
                matches_plan=True,
                test_coverage=TestCoverageAssessment(
                    covers_reported_behavior="unclear",
                    reasoning="Truncated.",
                ),
                summary="Needs human review.",
                review_incomplete=True,
            ),
            base_sha=commit_sha,
            diff_hash="h2",
        )
        return PipelineCaseOutcome(
            status="completed",
            task_id="t2",
            run_id="r2",
            commit_sha=commit_sha,
            report=_sample_report(),
            plan_approved=True,
            verification_result=vres2,
            verify_llm_calls=1,
            verify_tokens=300,
            sandbox_duration_ms=800,
            llm_calls=4,
            tokens=1200,
            latency_ms=1500.0,
        )

    summary = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="inv+plan+code+repair-v1+review-v1",
        commit_sha="sha-1",
        output_dir=tmp_path,
        case_executor=_mock_executor,
        pace_seconds=0.0,
        stage="verify",
    )
    assert summary.ran_cases == 2
    assert calls == ["c1", "c2"]

    # Second run with identical cache key skips both cases.
    summary_cached = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="inv+plan+code+repair-v1+review-v1",
        commit_sha="sha-1",
        output_dir=tmp_path,
        case_executor=_mock_executor,
        pace_seconds=0.0,
        stage="verify",
    )
    assert summary_cached.ran_cases == 0
    assert summary_cached.skipped_cached == 2

    assert summary.summary_path is not None
    md = summary.summary_path.read_text(encoding="utf-8")
    assert "## Verification Stage Metrics (Phase 6)" in md
    assert "visible tests are the only oracle" in md
    assert "NOT" in md

    assert summary.results_path is not None
    store = load_eval_store(summary.results_path, dataset_name=dataset.dataset)
    agg = aggregate_model_metrics(
        dataset,
        list(store.results.values()),
        model="openai/gpt-oss-120b",
    )
    assert agg.verify_applicable_cases == 2
    assert agg.verify_completed_cases == 2
    assert agg.verify_ready_for_review_count == 1
    assert agg.verify_needs_human_review_count == 1
    assert agg.verify_relevant_tests_passed_count == 1
    assert agg.verify_repair_attempted_cases == 1
    assert agg.verify_repair_attempts_total == 1
    assert agg.verify_repair_succeeded_count == 1
    assert agg.verify_scope_stop_count == 1
    assert agg.verify_review_incomplete_count == 1
    assert agg.verify_classification_counts == {"code_failure": 2, "passed": 1}


@pytest.mark.asyncio
async def test_cli_verify_requires_allow_eval_plan_approval() -> None:
    parser = build_arg_parser()
    args: argparse.Namespace = parser.parse_args(["--stage", "verify"])
    with pytest.raises(EvalConfigurationError, match="--allow-eval-plan-approval"):
        await _run_cli_live(args)
