from __future__ import annotations

import uuid
from typing import Any

import pytest
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    DeterministicPreChecks,
    ImplementationPlan,
    InvestigationReport,
    InvestigationRunMetadata,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    RelevantFile,
    ReviewReport,
    TestCounts,
    TestCoverageAssessment,
    TestRunResult,
    VerificationResult,
    compute_canonical_hash,
    compute_plan_hash,
)

from evaluation.investigation.run_eval import (
    EvalCase,
    EvalConfigurationError,
    EvalDataset,
    PipelineCaseOutcome,
    approve_eval_final_review_programmatically,
    build_arg_parser,
    execute_evaluation,
    render_markdown_summary,
    score_case_e2e,
)


def _sample_artifacts() -> tuple[
    PlanArtifactMetadata,
    CodeDiffArtifactMetadata,
    VerificationResult,
    list[TestRunResult],
]:
    plan = ImplementationPlan(
        objective="Fix bug in calc.py",
        summary="Update return expression in add().",
        steps=[PlanStep(id="s1", type="modify", description="Fix add", files=["app/calc.py"])],
        files_to_change=[PlanFileChange(path="app/calc.py", change="modify", reason="Fix bug")],
        tests=[PlanTest(path="tests/test_calc.py", action="update", description="Verify fix")],
        test_commands=["pytest tests/test_calc.py"],
        risks=[],
        assumptions=[],
    )
    plan_meta = PlanArtifactMetadata(
        version=1,
        content_hash=compute_plan_hash(plan),
        commit_sha="a" * 40,
        plan=plan,
        validation=PlanValidationResult(valid=True),
    )
    diff_meta = CodeDiffArtifactMetadata(
        base_sha="a" * 40,
        branch_name="agent/issue-12",
        files_changed=1,
        insertions=1,
        deletions=1,
        files=[CodeDiffFileStat(path="app/calc.py", insertions=1, deletions=1, status="modified")],
        diff_text="diff --git a/app/calc.py b/app/calc.py",
        truncated=False,
        content_hash=compute_canonical_hash({"base_sha": "a" * 40}),
    )
    test_run = TestRunResult(
        phase="relevant",
        command="pytest tests/test_calc.py",
        exit_code=0,
        duration_s=0.5,
        counts=TestCounts(passed=2, failed=0, errors=0, skipped=0),
        classification="passed",
    )
    ver = VerificationResult(
        outcome="ready_for_review",
        reasons=[],
        test_runs=[test_run.model_dump(mode="json")],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_calc.py"],
                reasoning="Tests cover add()",
            ),
            summary="Clean fix",
        ),
        pre_checks=DeterministicPreChecks(files_changed=1, insertions=1, deletions=1),
        base_sha="a" * 40,
        diff_hash=diff_meta.content_hash,
    )
    return plan_meta, diff_meta, ver, [test_run]


def test_score_case_e2e_sanitizes_and_verifies_claims() -> None:
    plan_meta, diff_meta, ver, test_runs = _sample_artifacts()
    metrics = score_case_e2e(
        task_id="task-1",
        run_id="run-1",
        issue_number=12,
        issue_title="Fix @everyone <script>alert(1)</script> <!-- hidden --> [link](https://evil.example)",
        plan_meta=plan_meta,
        diff_meta=diff_meta,
        verification_result=ver,
        test_runs=test_runs,
        total_tokens=1500,
        total_llm_calls=4,
        duration_ms=250.0,
    )
    assert metrics.outcome == "ready_for_review"
    assert metrics.pr_preview_built is True
    assert metrics.verify_pr_claims_passed is True
    assert len(metrics.body_sections_present) == 5
    assert metrics.sanitization_findings == []
    assert metrics.pr_created is False


def test_parser_accepts_e2e_and_create_pr_flags() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--stage",
            "e2e",
            "--allow-eval-plan-approval",
            "--create-pr",
            "--allow-eval-final-approval",
        ]
    )
    assert args.stage == "e2e"
    assert args.allow_eval_plan_approval is True
    assert args.create_pr is True
    assert args.allow_eval_final_approval is True


@pytest.mark.asyncio
async def test_approve_eval_final_review_requires_all_guards() -> None:
    class _DummyFactory:
        def __call__(self) -> Any:
            raise AssertionError("DB should not be touched when guards fail")

    with pytest.raises(EvalConfigurationError, match="--allow-eval-final-approval"):
        await approve_eval_final_review_programmatically(
            _DummyFactory(),  # type: ignore[arg-type]
            run_id=uuid.uuid4(),
            reviewer_id=uuid.uuid4(),
            allow_eval_final_approval=False,
            create_pr=True,
            github_write_enabled=True,
            expected_repo_full_name="octo/demo",
            actual_repo_full_name="octo/demo",
        )

    with pytest.raises(EvalConfigurationError, match="GITHUB_WRITE_ENABLED=true"):
        await approve_eval_final_review_programmatically(
            _DummyFactory(),  # type: ignore[arg-type]
            run_id=uuid.uuid4(),
            reviewer_id=uuid.uuid4(),
            allow_eval_final_approval=True,
            create_pr=True,
            github_write_enabled=False,
            expected_repo_full_name="octo/demo",
            actual_repo_full_name="octo/demo",
        )

    with pytest.raises(EvalConfigurationError, match="EVAL_REPO_FULL_NAME"):
        await approve_eval_final_review_programmatically(
            _DummyFactory(),  # type: ignore[arg-type]
            run_id=uuid.uuid4(),
            reviewer_id=uuid.uuid4(),
            allow_eval_final_approval=True,
            create_pr=True,
            github_write_enabled=True,
            expected_repo_full_name="octo/demo",
            actual_repo_full_name="other/repo",
        )


@pytest.mark.asyncio
async def test_execute_evaluation_e2e_renders_dataset_and_denominators(tmp_path: Any) -> None:
    plan_meta, diff_meta, ver, test_runs = _sample_artifacts()
    dataset = EvalDataset(
        dataset="sample-e2e-v1",
        cases=[
            EvalCase(
                id="c1",
                issue_number=12,
                expected_outcome="investigated",
                expected_files=["app/calc.py"],
            )
        ],
    )
    e2e = score_case_e2e(
        task_id="t1",
        run_id="r1",
        issue_number=12,
        issue_title="Fix calc bug",
        plan_meta=plan_meta,
        diff_meta=diff_meta,
        verification_result=ver,
        test_runs=test_runs,
        total_tokens=900,
        total_llm_calls=3,
        duration_ms=120.0,
    )

    async def _executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        return PipelineCaseOutcome(
            status="completed",
            task_id="t1",
            run_id="r1",
            commit_sha=sha,
            report=InvestigationReport(
                outcome="investigated",
                issue_summary="Bug in calc",
                relevant_files=[RelevantFile(path="app/calc.py", reason="Bug")],
                evidence=[],
                facts=[],
                hypotheses=[],
                missing_information=[],
                recommended_next_step="Fix",
                metadata=InvestigationRunMetadata(
                    llm_calls=1, tokens=200, model=model, prompt_version="v1"
                ),
            ),
            plan_metadata=plan_meta,
            plan_approved=True,
            code_diff_metadata=diff_meta,
            verification_result=ver,
            e2e_metrics=e2e,
            llm_calls=3,
            tokens=900,
            latency_ms=120.0,
        )

    summary = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="v1",
        commit_sha="a" * 40,
        output_dir=tmp_path,
        case_executor=_executor,
        stage="e2e",
    )
    assert summary.summary_path is not None
    md = summary.summary_path.read_text(encoding="utf-8")
    assert "End-to-End Stage Metrics (Phase 7)" in md
    assert "sample-e2e-v1" in md
    assert "100.0% (1/1)" in md
    assert "stopped_at_gate" in md
    _ = render_markdown_summary
