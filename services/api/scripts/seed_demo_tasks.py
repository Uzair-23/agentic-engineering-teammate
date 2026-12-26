from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

from shared_schemas import (
    FAILURE_REASON_CATALOG,
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEvidence,
    DeterministicPreChecks,
    FailureReason,
    ImplementationPlan,
    InvestigationFact,
    InvestigationOutcome,
    InvestigationReport,
    InvestigationRunMetadata,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    RelevantFile,
    ReviewReport,
    ReviewRisk,
    TestCounts,
    TestCoverageAssessment,
    TestRunResult,
    VerificationOutcome,
    VerificationResult,
    compute_canonical_hash,
    compute_plan_hash,
)
from sqlalchemy import CursorResult, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import load_settings
from app.db.session import create_async_engine_from_settings, create_session_factory
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
)
from scripts.seed_dev_data import seed_dev_data

DEMO_REPO_OWNER = "dev-example-org"
DEMO_PY_REPO_NAME = "demo-python-service"
DEMO_UNSUPPORTED_REPO_NAME = "demo-rust-crate"
DEMO_BASE_SHA = "a" * 40
DEMO_COMMIT_SHA = "b" * 40
DEMO_TREE_SHA = "c" * 40


@dataclass(frozen=True)
class DemoSeedResult:
    """Summary of demo records created."""

    user_id: UUID
    repository_id: UUID
    tasks_created: int
    events_created: int


@dataclass(frozen=True)
class DemoCleanResult:
    """Summary of demo records removed."""

    tasks_deleted: int
    repositories_deleted: int


def _require_development(environment: str) -> None:
    if environment.strip().lower() != "development":
        raise RuntimeError(
            f"seed_demo_tasks refuses to run when ENVIRONMENT={environment!r} "
            "(must be 'development')"
        )


def _build_demo_investigation(issue_title: str, outcome: InvestigationOutcome) -> dict[str, Any]:
    report = InvestigationReport(
        outcome=outcome,
        issue_summary=f"Demo investigation for: {issue_title}",
        expected_behavior="Operation completes without raising an unhandled exception.",
        observed_behavior="Edge-case input triggers a ValueError in parser.",
        relevant_files=[
            RelevantFile(path="src/app/parser.py", reason="Core parsing logic"),
            RelevantFile(path="tests/test_parser.py", reason="Unit tests for parser"),
        ],
        evidence=[
            CodeEvidence(
                id="ev-1",
                path="src/app/parser.py",
                start_line=18,
                end_line=26,
                snippet="def parse_items(raw: str) -> list[str]:\n    return raw.split(',')",
                verified=True,
            )
        ],
        facts=[
            InvestigationFact(
                statement="parse_items returns [''] on empty string input.",
                evidence_ids=["ev-1"],
            )
        ],
        hypotheses=[],
        missing_information=(
            ["Confirm whether whitespace-only strings should return [] or raise ValueError."]
            if outcome == "needs_clarification"
            else []
        ),
        recommended_next_step=(
            "Ask issue author to clarify whitespace behavior."
            if outcome == "needs_clarification"
            else "Proceed to implementation plan."
        ),
        metadata=InvestigationRunMetadata(
            llm_calls=2,
            tokens=1450,
            model="openai/gpt-oss-120b",
            prompt_version="investigation_v1",
            commit_sha=DEMO_BASE_SHA,
        ),
    )
    return report.model_dump(mode="json")


def _build_demo_plan(issue_title: str) -> tuple[dict[str, Any], str]:
    plan = ImplementationPlan(
        objective=f"Fix edge case for {issue_title}",
        summary=f"Safely handle empty input for {issue_title}.",
        steps=[
            PlanStep(
                id="step-1",
                type="modify",
                description="Guard empty input in parse_items.",
                files=["src/app/parser.py"],
            ),
            PlanStep(
                id="step-2",
                type="test",
                description="Add regression tests for empty and whitespace inputs.",
                files=["tests/test_parser.py"],
            ),
        ],
        files_to_change=[
            PlanFileChange(
                path="src/app/parser.py",
                change="modify",
                reason="Handle empty string safely.",
            )
        ],
        tests=[
            PlanTest(
                path="tests/test_parser.py",
                action="update",
                description="Verify empty string returns [].",
            )
        ],
        test_commands=["pytest -q tests/test_parser.py"],
        risks=[
            PlanRisk(
                description="Callers expecting [''] might observe [].",
                mitigation="Check all callers in src/app/.",
            )
        ],
        assumptions=["Empty input should yield an empty list."],
    )
    plan_hash = compute_plan_hash(plan)
    meta = PlanArtifactMetadata(
        version=1,
        plan=plan,
        content_hash=plan_hash,
        validation=PlanValidationResult(valid=True),
        commit_sha=DEMO_BASE_SHA,
        revision_round=0,
    )
    return meta.model_dump(mode="json"), plan_hash


def _build_demo_diff() -> tuple[dict[str, Any], str]:
    diff_text = (
        "--- a/src/app/parser.py\n"
        "+++ b/src/app/parser.py\n"
        "@@ -18,2 +18,4 @@\n"
        " def parse_items(raw: str) -> list[str]:\n"
        "+    if not raw.strip():\n"
        "+        return []\n"
        "     return raw.split(',')\n"
    )
    content_hash = compute_canonical_hash({"diff": diff_text})
    meta = CodeDiffArtifactMetadata(
        base_sha=DEMO_BASE_SHA,
        branch_name="agent/demo-fix",
        files_changed=1,
        insertions=2,
        deletions=0,
        files=[CodeDiffFileStat(path="src/app/parser.py", insertions=2, deletions=0)],
        diff_text=diff_text,
        content_hash=content_hash,
    )
    return meta.model_dump(mode="json"), content_hash


def _build_demo_test_run() -> dict[str, Any]:
    result = TestRunResult(
        phase="relevant",
        command="pytest -q tests/test_parser.py",
        exit_code=0,
        duration_s=0.18,
        counts=TestCounts(passed=4, failed=0, errors=0, skipped=0),
        classification="passed",
    )
    return result.model_dump(mode="json")


def _build_demo_verification(
    outcome: VerificationOutcome,
    diff_hash: str,
) -> tuple[dict[str, Any], str]:
    ver = VerificationResult(
        outcome=outcome,
        reasons=(
            ["Repair attempt limit reached"]
            if outcome == "needs_human_review"
            else ["All relevant tests and static checks passed."]
        ),
        test_runs=[_build_demo_test_run()],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            unrelated_changes=[],
            correctness_risks=[
                ReviewRisk(
                    severity="low",
                    description="Minimal localized change in parser.py",
                )
            ],
            security_risks=[],
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_parser.py"],
                reasoning="Regression tests cover empty and whitespace inputs.",
            ),
            summary="Diff matches approved plan and passes pytest.",
        ),
        pre_checks=DeterministicPreChecks(
            files_changed=1,
            insertions=2,
            deletions=0,
        ),
        base_sha=DEMO_BASE_SHA,
        diff_hash=diff_hash,
    )
    payload = ver.model_dump(mode="json")
    return payload, compute_canonical_hash(payload)


async def clean_demo_tasks(
    session: AsyncSession,
    *,
    environment: str,
) -> DemoCleanResult:
    """Delete only is_demo=True tasks and repositories (never real rows)."""
    _require_development(environment)
    deleted_tasks = cast(
        CursorResult[Any],
        await session.execute(delete(Task).where(Task.is_demo.is_(True))),
    )
    deleted_repos = cast(
        CursorResult[Any],
        await session.execute(delete(Repository).where(Repository.is_demo.is_(True))),
    )
    await session.commit()
    return DemoCleanResult(
        tasks_deleted=int(deleted_tasks.rowcount or 0),
        repositories_deleted=int(deleted_repos.rowcount or 0),
    )


async def _ensure_demo_repositories(
    session: AsyncSession,
    installation_id: UUID,
) -> tuple[Repository, Repository]:
    now = datetime.now(UTC)

    async def _upsert_repo(
        *,
        github_repo_id: int,
        name: str,
        language: str,
    ) -> Repository:
        repo = (
            await session.execute(
                select(Repository).where(
                    Repository.installation_id == installation_id,
                    Repository.owner == DEMO_REPO_OWNER,
                    Repository.name == name,
                )
            )
        ).scalar_one_or_none()
        if repo is None:
            repo = Repository(
                installation_id=installation_id,
                github_repo_id=github_repo_id,
                owner=DEMO_REPO_OWNER,
                name=name,
                default_branch="main",
                language=language,
                is_private=False,
                size_kb=256,
                archived=False,
                is_active=True,
                is_demo=True,
                synced_at=now,
            )
            session.add(repo)
            await session.flush()
        else:
            repo.is_demo = True
            repo.synced_at = now
        return repo

    py_repo = await _upsert_repo(
        github_repo_id=900001,
        name=DEMO_PY_REPO_NAME,
        language="Python",
    )
    rust_repo = await _upsert_repo(
        github_repo_id=900002,
        name=DEMO_UNSUPPORTED_REPO_NAME,
        language="Rust",
    )
    return py_repo, rust_repo


async def seed_demo_tasks(
    session: AsyncSession,
    *,
    environment: str,
    dev_user_email: str,
) -> DemoSeedResult:
    """Seed clearly marked demo tasks covering every UI and failure state."""
    _require_development(environment)

    # Clean any prior demo rows first so re-running is idempotent.
    await clean_demo_tasks(session, environment=environment)

    dev_seed = await seed_dev_data(session, dev_user_email)
    installation = (
        await session.execute(
            select(GitHubInstallation).where(GitHubInstallation.id == dev_seed.installation_id)
        )
    ).scalar_one()
    py_repo, _rust_repo = await _ensure_demo_repositories(session, installation.id)

    now = datetime.now(UTC)
    issue_counter = 1000
    tasks_created = 0
    events_created = 0

    async def _create_demo_task(
        *,
        slug: str,
        title: str,
        status: TaskStatus,
        stage: str | None,
        failure_reason: FailureReason | None = None,
        minutes_ago: int = 30,
        with_investigation: bool = True,
        investigation_outcome: InvestigationOutcome = "investigated",
        with_plan: bool = False,
        plan_approval_status: str | None = None,
        plan_approval_decision: str | None = None,
        with_diff: bool = False,
        with_verification: VerificationOutcome | None = None,
        final_approval_status: str | None = None,
        final_approval_decision: str | None = None,
        pr_state: str | None = None,
        publish_state: str | None = None,
        pr_failure_reason: FailureReason | None = None,
    ) -> None:
        nonlocal issue_counter, tasks_created, events_created
        issue_counter += 1
        created_at = now - timedelta(minutes=minutes_ago)
        task = Task(
            repository_id=py_repo.id,
            issue_number=issue_counter,
            issue_title=f"[DEMO] {title}",
            issue_url=f"https://github.com/{DEMO_REPO_OWNER}/{DEMO_PY_REPO_NAME}/issues/{issue_counter}",
            status=status,
            current_stage=stage,
            failure_reason=failure_reason.value if failure_reason else None,
            created_by=dev_seed.user_id,
            idempotency_key=f"demo:{slug}",
            is_demo=True,
            created_at=created_at,
            updated_at=created_at + timedelta(minutes=5),
        )
        session.add(task)
        await session.flush()
        tasks_created += 1

        is_terminal = status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
        run = TaskRun(
            task_id=task.id,
            status=status,
            started_at=created_at + timedelta(seconds=5),
            completed_at=(created_at + timedelta(minutes=4)) if is_terminal else None,
            created_at=created_at,
            updated_at=created_at + timedelta(minutes=4),
        )
        session.add(run)
        await session.flush()

        # Issue snapshot artifact (marked untrusted).
        session.add(
            Artifact(
                run_id=run.id,
                artifact_type="issue_snapshot",
                storage_key=f"demo/{task.id}/issue_snapshot.json",
                artifact_metadata={
                    "issue_number": issue_counter,
                    "title": task.issue_title,
                    "body": "Demo issue body for UI verification.",
                    "untrusted": True,
                },
                created_at=created_at + timedelta(seconds=1),
            )
        )

        # Baseline timeline events.
        base_events = [
            ("api", "task_created", {"issue_number": issue_counter}, 0),
            (
                "worker",
                "node_transition",
                {
                    "node": "understand_issue",
                    "from_stage": "queued",
                    "to_stage": "ANALYZING",
                    "status": "ok",
                },
                15,
            ),
            (
                "llm_router",
                "llm_call",
                {
                    "task_id": str(task.id),
                    "run_id": str(run.id),
                    "node": "understand_issue",
                    "provider": "groq",
                    "model": "openai/gpt-oss-120b",
                    "input_tokens": 620,
                    "output_tokens": 210,
                    "reasoning_tokens": 90,
                    "total_tokens": 920,
                    "latency_ms": 640,
                    "retries": 0,
                    "fallback_used": False,
                    "outcome": "ok",
                },
                20,
            ),
        ]
        for agent, event_type, payload, offset_s in base_events:
            session.add(
                AgentEvent(
                    task_id=task.id,
                    run_id=run.id,
                    agent=agent,
                    event_type=event_type,
                    payload=payload,
                    created_at=created_at + timedelta(seconds=offset_s),
                )
            )
            events_created += 1

        session.add(
            ToolExecution(
                run_id=run.id,
                tool_name="search_code",
                input_summary={"query": "parse_items", "matches": 2},
                status="success",
                duration_ms=42,
                created_at=created_at + timedelta(seconds=25),
            )
        )

        if with_investigation:
            session.add(
                Artifact(
                    run_id=run.id,
                    artifact_type="investigation_report",
                    storage_key=f"demo/{task.id}/investigation.json",
                    artifact_metadata=_build_demo_investigation(title, investigation_outcome),
                    created_at=created_at + timedelta(seconds=40),
                )
            )

        plan_artifact_id: UUID | None = None
        plan_hash: str | None = None
        if with_plan:
            plan_meta, plan_hash = _build_demo_plan(title)
            plan_art = Artifact(
                run_id=run.id,
                artifact_type="implementation_plan",
                storage_key=f"demo/{task.id}/plan_v1.json",
                artifact_metadata=plan_meta,
                created_at=created_at + timedelta(seconds=60),
            )
            session.add(plan_art)
            await session.flush()
            plan_artifact_id = plan_art.id

            if plan_approval_status is not None:
                session.add(
                    Approval(
                        run_id=run.id,
                        approval_type="plan",
                        status=plan_approval_status,
                        plan_artifact_id=plan_artifact_id,
                        plan_version=1,
                        plan_hash=plan_hash,
                        decision=plan_approval_decision,
                        decided_by=dev_seed.user_id if plan_approval_decision else None,
                        decided_at=(
                            created_at + timedelta(seconds=90) if plan_approval_decision else None
                        ),
                        expires_at=now + timedelta(hours=23),
                        applied_at=(
                            created_at + timedelta(seconds=95)
                            if plan_approval_decision == "approved"
                            else None
                        ),
                    )
                )

        diff_artifact_id: UUID | None = None
        diff_hash: str | None = None
        if with_diff:
            diff_meta, diff_hash = _build_demo_diff()
            diff_art = Artifact(
                run_id=run.id,
                artifact_type="code_diff",
                storage_key=f"demo/{task.id}/diff.json",
                artifact_metadata=diff_meta,
                created_at=created_at + timedelta(seconds=120),
            )
            session.add(diff_art)
            await session.flush()
            diff_artifact_id = diff_art.id

            session.add(
                Artifact(
                    run_id=run.id,
                    artifact_type="test_run_result",
                    storage_key=f"demo/{task.id}/test_run.json",
                    artifact_metadata=_build_demo_test_run(),
                    created_at=created_at + timedelta(seconds=140),
                )
            )
            session.add(
                ToolExecution(
                    run_id=run.id,
                    tool_name="run_allowed_command",
                    input_summary={"command": "pytest -q tests/test_parser.py", "exit_code": 0},
                    status="success",
                    duration_ms=180,
                    created_at=created_at + timedelta(seconds=140),
                )
            )

        if with_verification is not None and diff_hash is not None:
            ver_meta, ver_hash = _build_demo_verification(with_verification, diff_hash)
            ver_art = Artifact(
                run_id=run.id,
                artifact_type="verification_result",
                storage_key=f"demo/{task.id}/verification.json",
                artifact_metadata=ver_meta,
                created_at=created_at + timedelta(seconds=160),
            )
            session.add(ver_art)
            await session.flush()

            if final_approval_status is not None:
                session.add(
                    Approval(
                        run_id=run.id,
                        approval_type="final_review",
                        status=final_approval_status,
                        diff_artifact_id=diff_artifact_id,
                        verification_artifact_id=ver_art.id,
                        diff_hash=diff_hash,
                        verification_result_hash=ver_hash,
                        base_sha=DEMO_BASE_SHA,
                        decision=final_approval_decision,
                        decided_by=dev_seed.user_id if final_approval_decision else None,
                        decided_at=(
                            created_at + timedelta(seconds=180) if final_approval_decision else None
                        ),
                        expires_at=now + timedelta(hours=22),
                        applied_at=(
                            created_at + timedelta(seconds=185)
                            if final_approval_decision == "approved"
                            else None
                        ),
                    )
                )

        if publish_state is not None:
            has_pr_num = pr_state is not None
            pr_num = issue_counter + 5000 if has_pr_num else None
            session.add(
                PullRequest(
                    task_id=task.id,
                    run_id=run.id,
                    repository_id=py_repo.id,
                    branch_name=f"agent/demo-{slug[:24]}-{issue_counter}",
                    base_sha=DEMO_BASE_SHA,
                    base_branch="main",
                    commit_sha=DEMO_COMMIT_SHA,
                    tree_sha=DEMO_TREE_SHA,
                    pr_number=pr_num,
                    pr_node_id=f"PR_demo_{issue_counter}" if has_pr_num else None,
                    pr_url=(
                        f"https://github.com/{DEMO_REPO_OWNER}/{DEMO_PY_REPO_NAME}/pull/{pr_num}"
                        if has_pr_num
                        else None
                    ),
                    pr_state=pr_state,
                    publish_state=publish_state,
                    failure_reason=pr_failure_reason.value if pr_failure_reason else None,
                    last_error=(
                        "GitHub API returned 502 during draft PR creation"
                        if pr_failure_reason
                        else None
                    ),
                    attempts=1,
                    merged_at=(created_at + timedelta(minutes=10))
                    if pr_state == "merged"
                    else None,
                )
            )

    # 1. Running at every stage
    running_stages = [
        (
            "running-created",
            "Task created (pending enqueue)",
            TaskStatus.CREATED,
            "created",
            False,
            False,
            False,
        ),
        (
            "running-queued",
            "Task queued for worker",
            TaskStatus.QUEUED,
            "queued",
            False,
            False,
            False,
        ),
        (
            "running-analyzing",
            "Investigating parser bug",
            TaskStatus.ANALYZING,
            "ANALYZING",
            True,
            False,
            False,
        ),
        (
            "running-plan-approved",
            "Provisioning isolated sandbox",
            TaskStatus.PLANNING_APPROVED,
            "PLANNING_APPROVED",
            True,
            True,
            False,
        ),
        (
            "running-coding",
            "Generating and applying patch",
            TaskStatus.CODING,
            "CODING",
            True,
            True,
            True,
        ),
        (
            "running-testing",
            "Running pytest suite in sandbox",
            TaskStatus.TESTING,
            "TESTING",
            True,
            True,
            True,
        ),
        (
            "running-reviewing",
            "Reviewing diff and secret scan",
            TaskStatus.REVIEWING,
            "REVIEWING",
            True,
            True,
            True,
        ),
        (
            "running-creating-pr",
            "Pushing branch and opening draft PR",
            TaskStatus.CREATING_PR,
            "CREATING_PR",
            True,
            True,
            True,
        ),
    ]
    for slug, title, st, stage, inv, plan, diff in running_stages:
        await _create_demo_task(
            slug=slug,
            title=title,
            status=st,
            stage=stage,
            with_investigation=inv,
            with_plan=plan,
            plan_approval_status="approved" if plan else None,
            plan_approval_decision="approved" if plan else None,
            with_diff=diff,
        )

    # 2. Awaiting plan approval
    await _create_demo_task(
        slug="awaiting-plan-approval",
        title="Await plan approval for CSV parser fix",
        status=TaskStatus.AWAITING_PLAN_APPROVAL,
        stage="await_plan_approval",
        with_plan=True,
        plan_approval_status="pending",
    )

    # 3. Awaiting human review variants
    await _create_demo_task(
        slug="final-review-ready",
        title="Final review ready to open draft PR",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        stage="REVIEWING",
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="ready_for_review",
        final_approval_status="pending",
    )
    await _create_demo_task(
        slug="final-review-needs-human",
        title="Needs human review after repair attempts",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        stage="needs_human_review",
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="needs_human_review",
        final_approval_status="pending",
    )
    await _create_demo_task(
        slug="needs-clarification",
        title="Needs clarification on whitespace handling",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        stage="ANALYZING",
        investigation_outcome="needs_clarification",
    )
    await _create_demo_task(
        slug="out-of-scope",
        title="Repair stopped: fix requires out-of-scope file",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        stage="REPAIR_OUT_OF_SCOPE",
        failure_reason=FailureReason.REPAIR_OUT_OF_SCOPE,
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="needs_human_review",
    )

    # 4. PR created in all pr_states (draft, open, merged, closed)
    for pr_state in ("draft", "open", "merged", "closed"):
        await _create_demo_task(
            slug=f"pr-{pr_state}",
            title=f"Completed task with {pr_state} PR",
            status=TaskStatus.COMPLETED,
            stage="completed",
            with_plan=True,
            plan_approval_status="approved",
            plan_approval_decision="approved",
            with_diff=True,
            with_verification="ready_for_review",
            final_approval_status="approved",
            final_approval_decision="approved",
            pr_state=pr_state,
            publish_state="PR_CREATED",
        )

    # 5. Partial PR failure with retry available
    await _create_demo_task(
        slug="pr-retry-available",
        title="Branch pushed, draft PR creation retry available",
        status=TaskStatus.CREATING_PR,
        stage="pr_retry_available",
        failure_reason=FailureReason.PR_CREATE_FAILED,
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="ready_for_review",
        final_approval_status="approved",
        final_approval_decision="approved",
        publish_state="BRANCH_CREATED",
        pr_failure_reason=FailureReason.PR_CREATE_FAILED,
    )

    # 6. Rejected, Expired, Cancelled
    await _create_demo_task(
        slug="rejected-plan",
        title="Plan rejected by developer",
        status=TaskStatus.CANCELLED,
        stage="await_plan_approval",
        failure_reason=FailureReason.PLAN_REJECTED,
        with_plan=True,
        plan_approval_status="rejected",
        plan_approval_decision="rejected",
    )
    await _create_demo_task(
        slug="rejected-final-review",
        title="Final review rejected by developer",
        status=TaskStatus.CANCELLED,
        stage="needs_human_review",
        failure_reason=FailureReason.FINAL_REVIEW_REJECTED,
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="ready_for_review",
        final_approval_status="rejected",
        final_approval_decision="rejected",
    )
    await _create_demo_task(
        slug="expired-plan",
        title="Plan approval expired after 24h",
        status=TaskStatus.CANCELLED,
        stage="await_plan_approval",
        failure_reason=FailureReason.APPROVAL_EXPIRED,
        with_plan=True,
        plan_approval_status="expired",
    )
    await _create_demo_task(
        slug="expired-final-review",
        title="Final review expired after 24h",
        status=TaskStatus.CANCELLED,
        stage="final_review",
        failure_reason=FailureReason.FINAL_REVIEW_EXPIRED,
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
        with_diff=True,
        with_verification="ready_for_review",
        final_approval_status="expired",
    )
    await _create_demo_task(
        slug="cancelled-by-user",
        title="Task cancelled by user during coding",
        status=TaskStatus.CANCELLED,
        stage="CODING",
        failure_reason=FailureReason.CANCELLED_BY_USER,
        with_plan=True,
        plan_approval_status="approved",
        plan_approval_decision="approved",
    )

    # 7. One FAILED task per FailureReason in the catalog
    for idx, reason in enumerate(sorted(FAILURE_REASON_CATALOG.keys(), key=str)):
        info = FAILURE_REASON_CATALOG[reason]
        await _create_demo_task(
            slug=f"failed-{reason.value.lower()}",
            title=f"Failed ({reason.value}): {info.title}",
            status=TaskStatus.FAILED,
            stage="failed",
            failure_reason=reason,
            minutes_ago=60 + idx * 10,
        )

    await session.commit()
    return DemoSeedResult(
        user_id=dev_seed.user_id,
        repository_id=py_repo.id,
        tasks_created=tasks_created,
        events_created=events_created,
    )


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Seed or clean dev-only demo tasks.")
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Delete only is_demo=True rows without seeding new ones.",
    )
    args = parser.parse_args()

    settings = load_settings()
    _require_development(settings.ENVIRONMENT)

    engine = create_async_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            if args.clean:
                cleaned = await clean_demo_tasks(session, environment=settings.ENVIRONMENT)
                print(
                    "[DEMO DATA] Cleaned demo rows: "
                    f"tasks={cleaned.tasks_deleted}, repositories={cleaned.repositories_deleted}"
                )
            else:
                seeded = await seed_demo_tasks(
                    session,
                    environment=settings.ENVIRONMENT,
                    dev_user_email=str(settings.DEV_USER_EMAIL),
                )
                print(
                    "[DEMO DATA] Seeded demo tasks: "
                    f"tasks={seeded.tasks_created}, events={seeded.events_created}, "
                    f"repository_id={seeded.repository_id}"
                )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
