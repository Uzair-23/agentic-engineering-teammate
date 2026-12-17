from __future__ import annotations

import json
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import PostgresDsn, RedisDsn

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
for _path in (str(_REPO_ROOT), str(_WORKER_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from app.models import (  # noqa: E402
    AgentEvent,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
)
from checkout.service import CheckoutReport  # noqa: E402
from shared_schemas import (  # noqa: E402
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    CodeEvidence,
    FileEdit,
    ImplementationPlan,
    InvestigationFact,
    InvestigationHypothesis,
    InvestigationReport,
    InvestigationRunMetadata,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    RelevantFile,
    StaticCheckEntry,
    StaticCheckReport,
    TextReplacement,
    compute_plan_hash,
)

from core.config import WorkerSettings  # noqa: E402
from evaluation.investigation.run_eval import (  # noqa: E402
    EvalCase,
    EvalConfigurationError,
    EvalDataset,
    PipelineCaseOutcome,
    _run_cli_live,
    aggregate_model_metrics,
    approve_eval_plan_programmatically,
    build_arg_parser,
    execute_evaluation,
    load_eval_store,
    parse_repo_full_name,
    render_markdown_summary,
    score_case_code,
    score_case_plan,
    score_case_report,
    select_cases,
)
from llm import RateLimitExceededError  # noqa: E402
from worker.runner import run_investigation_async  # noqa: E402


def _make_dataset() -> EvalDataset:
    return EvalDataset(
        dataset="sample-eval-v1",
        cases=[
            EvalCase(
                id="c1-bug",
                issue_number=1,
                expected_outcome="investigated",
                expected_files=["src/app/slicing.py", "tests/test_slicing.py"],
            ),
            EvalCase(
                id="c2-vague",
                issue_number=2,
                expected_outcome="needs_clarification",
                expected_files=[],
            ),
            EvalCase(
                id="c3-oob",
                issue_number=3,
                expected_outcome="investigated",
                expected_files=["src/app/parser.py"],
            ),
        ],
    )


def _make_report(
    *,
    outcome: str = "investigated",
    relevant_paths: list[str] | None = None,
    verified_flags: list[bool] | None = None,
    model: str = "openai/gpt-oss-120b",
    commit_sha: str = "sha-1111",
    llm_calls: int = 2,
    tokens: int = 1200,
) -> InvestigationReport:
    paths = (
        relevant_paths if relevant_paths is not None else ["src/app/slicing.py", "src/app/extra.py"]
    )
    flags = verified_flags if verified_flags is not None else [True, False]
    evidence = [
        CodeEvidence(
            id=f"ev-{i + 1}",
            path=paths[0] if paths else "src/app/slicing.py",
            start_line=10 + i,
            end_line=12 + i,
            snippet=f"line {i}",
            verified=flag,
        )
        for i, flag in enumerate(flags)
    ]
    return InvestigationReport(
        outcome=outcome,  # type: ignore[arg-type]
        issue_summary="Test summary",
        expected_behavior="Expected behavior",
        observed_behavior="Observed behavior",
        relevant_files=[RelevantFile(path=p, reason="Relevant") for p in paths],
        evidence=evidence,
        facts=[
            InvestigationFact(
                statement="Observed line in file.",
                evidence_ids=[evidence[0].id],
            )
        ]
        if evidence
        else [],
        hypotheses=[
            InvestigationHypothesis(
                description="Likely bug in helper.",
                evidence_ids=[evidence[0].id],
                confidence=0.8,
            )
        ]
        if evidence
        else [],
        missing_information=["Provide input fixture."] if outcome == "needs_clarification" else [],
        recommended_next_step="Review evidence.",
        metadata=InvestigationRunMetadata(
            llm_calls=llm_calls,
            tokens=tokens,
            model=model,
            prompt_version="investigation-v1",
            commit_sha=commit_sha,
        ),
    )


def test_parse_repo_full_name_requires_owner_and_repo() -> None:
    with pytest.raises(EvalConfigurationError):
        parse_repo_full_name(None)
    with pytest.raises(EvalConfigurationError):
        parse_repo_full_name("just-a-repo")
    with pytest.raises(EvalConfigurationError):
        parse_repo_full_name("owner/repo/extra")
    assert parse_repo_full_name("acme/textkit") == ("acme", "textkit")


def test_score_case_report_computes_separate_deterministic_metrics() -> None:
    case = EvalCase(
        id="c1",
        issue_number=1,
        expected_outcome="investigated",
        expected_files=["src/app/slicing.py", "tests/test_slicing.py"],
    )
    report = _make_report(
        outcome="investigated",
        relevant_paths=["./src/app/slicing.py", "src/app/other.py"],
        verified_flags=[True, True, False],
        llm_calls=2,
        tokens=1500,
    )

    metrics = score_case_report(
        case,
        report,
        commit_sha="sha-1111",
        prompt_version="investigation-v1",
        model="openai/gpt-oss-120b",
        task_id="task-1",
        run_id="run-1",
        latency_ms=420.5,
    )

    assert metrics.outcome_match is True
    assert metrics.relevant_file_hits == 1
    assert metrics.relevant_file_recall == pytest.approx(0.5)
    assert metrics.relevant_file_precision == pytest.approx(0.5)
    assert metrics.verified_evidence == 2
    assert metrics.total_evidence == 3
    assert metrics.evidence_verification_rate == pytest.approx(2 / 3)
    assert metrics.llm_calls == 2
    assert metrics.tokens == 1500
    assert metrics.latency_ms == 420.5


def test_select_cases_supports_cases_filter_and_limit() -> None:
    dataset = _make_dataset()
    selected = select_cases(dataset, case_ids=["c3-oob", "c1-bug"], limit=1)
    assert [c.id for c in selected] == ["c1-bug"]

    with pytest.raises(EvalConfigurationError):
        select_cases(dataset, case_ids=["missing-case"])


@pytest.mark.asyncio
async def test_caching_skips_completed_and_dry_run_makes_zero_calls(tmp_path: Path) -> None:
    dataset = _make_dataset()
    calls: list[tuple[str, str, str]] = []

    async def _executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        calls.append((case.id, sha, model))
        report = _make_report(
            outcome=case.expected_outcome,
            relevant_paths=case.expected_files or [],
            verified_flags=[True] if case.expected_files else [],
            model=model,
            commit_sha=sha,
        )
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=report,
            llm_calls=report.metadata.llm_calls,
            tokens=report.metadata.tokens,
            latency_ms=100.0,
        )

    # First run with --limit 2
    summary1 = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-aaa",
        output_dir=tmp_path,
        case_executor=_executor,
        limit=2,
    )
    assert summary1.ran_cases == 2
    assert summary1.skipped_cached == 0
    assert [c[0] for c in calls] == ["c1-bug", "c2-vague"]

    # Dry run must make 0 executor calls and show 2 cached, 1 to run
    dry = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-aaa",
        output_dir=tmp_path,
        case_executor=_executor,
        dry_run=True,
    )
    assert dry.ran_cases == 0
    assert dry.skipped_cached == 2
    assert [(p.case_id, p.action) for p in dry.planned] == [
        ("c1-bug", "skip_cached"),
        ("c2-vague", "skip_cached"),
        ("c3-oob", "run"),
    ]
    assert len(calls) == 2

    # Rerun without limit skips the 2 cached and executes only c3-oob
    summary2 = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-aaa",
        output_dir=tmp_path,
        case_executor=_executor,
    )
    assert summary2.ran_cases == 1
    assert summary2.skipped_cached == 2
    assert calls[2] == ("c3-oob", "sha-aaa", "openai/gpt-oss-120b")

    # Changing commit SHA or model triggers a fresh run
    summary3 = await execute_evaluation(
        dataset=dataset,
        model="qwen/qwen3.8-27b",
        prompt_version="investigation-v1",
        commit_sha="sha-aaa",
        output_dir=tmp_path,
        case_executor=_executor,
        limit=1,
    )
    assert summary3.ran_cases == 1
    assert calls[-1] == ("c1-bug", "sha-aaa", "qwen/qwen3.8-27b")


@pytest.mark.asyncio
async def test_stops_cleanly_on_tpd_exhausted_and_saves_partial_results(tmp_path: Path) -> None:
    dataset = _make_dataset()
    attempted: list[str] = []

    async def _executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        attempted.append(case.id)
        if case.id == "c1-bug":
            return PipelineCaseOutcome(
                status="completed",
                commit_sha=sha,
                report=_make_report(
                    outcome="investigated",
                    relevant_paths=["src/app/slicing.py"],
                    verified_flags=[True],
                    model=model,
                    commit_sha=sha,
                ),
                llm_calls=2,
                tokens=900,
                latency_ms=250.0,
            )
        return PipelineCaseOutcome(
            status="quota_exhausted",
            commit_sha=sha,
            llm_calls=0,
            tokens=0,
            latency_ms=20.0,
            failure_reason="RATE_LIMIT_TPD_EXHAUSTED",
            quota_limit_kind="tpd_exhausted",
        )

    summary = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-bbb",
        output_dir=tmp_path,
        case_executor=_executor,
    )

    assert attempted == ["c1-bug", "c2-vague"]  # c3-oob was never attempted
    assert summary.stopped_due_to_quota is True
    assert summary.quota_limit_kind == "tpd_exhausted"
    assert summary.results_path is not None and summary.results_path.is_file()
    assert summary.summary_path is not None and summary.summary_path.is_file()

    # On next rerun after quota resets, c1-bug is cached while c2-vague is NOT skipped
    retried: list[str] = []

    async def _recovery_executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        retried.append(case.id)
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=_make_report(
                outcome=case.expected_outcome,
                relevant_paths=case.expected_files,
                verified_flags=[True] if case.expected_files else [],
                model=model,
                commit_sha=sha,
            ),
            llm_calls=1,
            tokens=500,
            latency_ms=100.0,
        )

    rerun = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-bbb",
        output_dir=tmp_path,
        case_executor=_recovery_executor,
    )
    assert rerun.skipped_cached == 1
    assert retried == ["c2-vague", "c3-oob"]


@pytest.mark.asyncio
async def test_side_by_side_model_comparison_summary_and_denominators(tmp_path: Path) -> None:
    dataset = _make_dataset()

    async def _model_a(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        # Model A gets 2/2 outcomes right on first 2 cases, 1/2 recall on c1-bug
        paths = ["src/app/slicing.py"] if case.id == "c1-bug" else []
        flags = [True, False] if case.id == "c1-bug" else []
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=_make_report(
                outcome=case.expected_outcome,
                relevant_paths=paths,
                verified_flags=flags,
                model=model,
                commit_sha=sha,
                llm_calls=2,
                tokens=1000,
            ),
            llm_calls=2,
            tokens=1000,
            latency_ms=200.0,
        )

    async def _model_b(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        # Model B gets 2/2 relevant files on c1-bug and 2/2 verified evidence
        paths = ["src/app/slicing.py", "tests/test_slicing.py"] if case.id == "c1-bug" else []
        flags = [True, True] if case.id == "c1-bug" else []
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=_make_report(
                outcome=case.expected_outcome,
                relevant_paths=paths,
                verified_flags=flags,
                model=model,
                commit_sha=sha,
                llm_calls=1,
                tokens=600,
            ),
            llm_calls=1,
            tokens=600,
            latency_ms=150.0,
        )

    await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="sha-cmp",
        output_dir=tmp_path,
        case_executor=_model_a,
        limit=2,
    )
    summary = await execute_evaluation(
        dataset=dataset,
        model="qwen/qwen3.8-27b",
        prompt_version="investigation-v1",
        commit_sha="sha-cmp",
        output_dir=tmp_path,
        case_executor=_model_b,
        limit=2,
    )

    assert summary.summary_path is not None
    md = summary.summary_path.read_text(encoding="utf-8")
    assert "sample-eval-v1" in md
    assert "`openai/gpt-oss-120b`" in md
    assert "`qwen/qwen3.8-27b`" in md
    assert "Side-by-Side Model Comparison" in md
    assert "2/2" in md  # Outcome match denominator
    assert "1/2" in md  # Model A recall & evidence verification rate
    assert "Combined" not in md

    loaded = load_eval_store(tmp_path / "results.json", dataset_name="sample-eval-v1")
    assert len(loaded.results) == 4
    raw_json = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert raw_json["dataset"] == "sample-eval-v1"


def test_cli_parser_flags() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(
        ["--limit", "3", "--cases", "c1-precise,c6-vague", "--dry-run", "--pace-seconds", "0.5"]
    )
    assert args.limit == 3
    assert args.cases == "c1-precise,c6-vague"
    assert args.dry_run is True
    assert args.pace_seconds == 0.5


@pytest.mark.asyncio
async def test_worker_runner_records_rate_limit_tpd_exhausted_reason(tmp_path: Path) -> None:
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    inst_id = uuid.uuid4()

    task = Task(
        id=task_id,
        repository_id=repo_id,
        issue_number=1,
        status=TaskStatus.QUEUED,
        current_stage="queued",
        created_by=uuid.uuid4(),
        idempotency_key="idem-tpd",
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.QUEUED)
    repo = Repository(
        id=repo_id,
        installation_id=inst_id,
        github_repo_id=99,
        owner="acme",
        name="textkit",
        is_active=True,
    )
    inst = GitHubInstallation(id=inst_id, user_id=task.created_by, installation_id=77)
    recorded_events: list[tuple[str, dict[str, Any]]] = []

    class _FakeSession:
        def add(self, obj: Any) -> None:
            if isinstance(obj, AgentEvent):
                recorded_events.append((obj.event_type, dict(obj.payload or {})))

        async def execute(self, stmt: Any) -> Any:
            sql = str(stmt)

            class _Res:
                def __init__(self, scalar: Any = None, row: Any = None) -> None:
                    self._scalar = scalar
                    self._row = row

                def scalar_one_or_none(self) -> Any:
                    return self._scalar

                def scalar_one(self) -> Any:
                    return self._scalar

                def first(self) -> Any:
                    return self._row

            if sql.lstrip().startswith("SELECT tasks.status"):
                return _Res(scalar=task.status)
            if "FROM tasks" in sql:
                return _Res(scalar=task)
            if "FROM task_runs" in sql:
                return _Res(scalar=run)
            if "FROM repositories" in sql:
                return _Res(row=(repo, inst))
            return _Res()

        async def commit(self) -> None:
            return None

    class _SessionFactory:
        @asynccontextmanager
        async def __call__(self) -> AsyncIterator[_FakeSession]:
            yield _FakeSession()

    class _FakeRedis:
        async def set(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        async def get(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def delete(self, *_args: Any, **_kwargs: Any) -> int:
            return 1

    settings = WorkerSettings(
        GROQ_API_KEY="test-key",  # type: ignore[arg-type]
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=30,
        LLM_PRIMARY_RPD=1000,
        LLM_PRIMARY_TPM=8000,
        LLM_PRIMARY_TPD=200000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-20b",
        LLM_FALLBACK_ENABLED=False,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        TASK_TOKEN_BUDGET=30000,
        LLM_REQUEST_TIMEOUT_SECONDS=60.0,
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://user:pass@localhost:5432/app"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CHECKOUT_WORKSPACE_ROOT=tmp_path,
    )

    async def _fake_checkout(*_args: Any, **_kwargs: Any) -> CheckoutReport:
        repo_dir = tmp_path / str(run_id) / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        return CheckoutReport(
            commit_sha="sha-111",
            default_branch="main",
            file_count=1,
            size_bytes=10,
            detected_markers=["pyproject.toml"],
            detected_language="python",
            workspace_path=str(repo_dir),
        )

    async def _tpd_failing_pipeline(_ctx: Any) -> Any:
        raise RateLimitExceededError(
            "groq",
            "openai/gpt-oss-120b",
            "Daily TPD exhausted",
            limit_kind="tpd_exhausted",
            limit=200000,
        )

    class _DummyRouter:
        pass

    class _DummyGitHubClient:
        pass

    outcome = await run_investigation_async(
        str(task_id),
        str(run_id),
        settings=settings,
        session_factory=_SessionFactory(),  # type: ignore[arg-type]
        redis_client=_FakeRedis(),  # type: ignore[arg-type]
        github_client=_DummyGitHubClient(),  # type: ignore[arg-type]
        router=_DummyRouter(),  # type: ignore[arg-type]
        checkout_fn=_fake_checkout,
        pipeline_fn=_tpd_failing_pipeline,
    )

    assert outcome == "failed"
    assert task.status == TaskStatus.FAILED
    assert task.failure_reason == "RATE_LIMIT_TPD_EXHAUSTED"
    failed_events = [payload for kind, payload in recorded_events if kind == "run_failed"]
    assert len(failed_events) == 1
    assert failed_events[0]["limit_kind"] == "tpd_exhausted"


def _make_plan_meta(
    *,
    files: list[str],
    commands: list[str],
    valid: bool = True,
    repair_attempts: int = 0,
) -> PlanArtifactMetadata:
    plan = ImplementationPlan(
        objective="Fix target bug",
        summary="Update code and add tests.",
        steps=[
            PlanStep(id="s1", type="inspect", description="Inspect code", files=files),
            PlanStep(id="s2", type="modify", description="Modify code", files=files),
            PlanStep(id="s3", type="test", description="Run pytest", files=["tests/test_x.py"]),
        ],
        files_to_change=[PlanFileChange(path=p, change="modify", reason="Fix") for p in files],
        tests=[PlanTest(path="tests/test_x.py", action="update", description="Test fix")],
        test_commands=commands,
        risks=[PlanRisk(description="Regression", mitigation="Tests")],
        assumptions=["Python 3.12"],
    )
    return PlanArtifactMetadata(
        version=1,
        plan=plan,
        content_hash=compute_plan_hash(plan),
        validation=PlanValidationResult(
            valid=valid,
            blocking_errors=[] if valid else ["bad path"],
            warnings=[],
            repair_attempts=repair_attempts,
        ),
        commit_sha="sha-aaa",
        revision_round=0,
    )


def test_score_case_plan_and_cli_stage_flag() -> None:
    parser = build_arg_parser()
    parsed = parser.parse_args(["--stage", "plan"])
    assert parsed.stage == "plan"
    assert parser.parse_args([]).stage == "investigation"

    case = EvalCase(
        id="c1",
        issue_number=1,
        expected_outcome="investigated",
        expected_files=["src/app/slicing.py", "tests/test_slicing.py"],
    )
    meta = _make_plan_meta(
        files=["./src/app/slicing.py", "src/app/extra.py"],
        commands=["pytest tests/test_slicing.py", "pytest; rm -rf /"],
        valid=True,
        repair_attempts=1,
    )
    pm = score_case_plan(case, meta, plan_llm_calls=2, plan_tokens=950)
    assert pm.plan_present is True
    assert pm.valid_first_attempt is False
    assert pm.valid_after_repair is True
    assert pm.expected_files_hits == 1
    assert pm.expected_files_total == 2
    assert pm.files_to_change_recall == pytest.approx(0.5)
    assert pm.allowed_test_commands == 1
    assert pm.total_test_commands == 2
    assert pm.allowed_commands_share == pytest.approx(0.5)
    assert pm.steps_count == 3
    assert pm.files_to_change_count == 2
    assert pm.plan_llm_calls == 2
    assert pm.plan_tokens == 950


@pytest.mark.asyncio
async def test_execute_evaluation_stage_plan_caches_and_reports_separate_denominators(
    tmp_path: Path,
) -> None:
    dataset = _make_dataset()
    calls: list[str] = []

    async def _executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        calls.append(case.id)
        report = _make_report(
            outcome=case.expected_outcome,
            relevant_paths=case.expected_files or [],
            verified_flags=[True] if case.expected_files else [],
            model=model,
            commit_sha=sha,
        )
        if case.id == "c1-bug":
            plan_meta = _make_plan_meta(
                files=["src/app/slicing.py", "tests/test_slicing.py"],
                commands=["pytest tests/test_slicing.py"],
                valid=True,
                repair_attempts=0,
            )
            return PipelineCaseOutcome(
                status="completed",
                commit_sha=sha,
                report=report,
                plan_metadata=plan_meta,
                plan_llm_calls=1,
                plan_tokens=400,
                llm_calls=3,
                tokens=1600,
                latency_ms=100.0,
            )
        if case.id == "c3-oob":
            plan_meta = _make_plan_meta(
                files=["src/app/other.py"],
                commands=["pytest", "curl https://evil.example"],
                valid=True,
                repair_attempts=1,
            )
            return PipelineCaseOutcome(
                status="completed",
                commit_sha=sha,
                report=report,
                plan_metadata=plan_meta,
                plan_llm_calls=2,
                plan_tokens=800,
                llm_calls=4,
                tokens=2000,
                latency_ms=120.0,
            )
        # c2-vague has expected_outcome="needs_clarification" -> no plan metrics
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=report,
            llm_calls=1,
            tokens=300,
            latency_ms=50.0,
        )

    summary = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1+planning-v1",
        commit_sha="sha-plan-1",
        output_dir=tmp_path,
        case_executor=_executor,
        stage="plan",
    )
    assert summary.ran_cases == 3
    assert calls == ["c1-bug", "c2-vague", "c3-oob"]

    # Second run with same (case_id, commit_sha, prompt_version, model) hits cache (0 calls)
    summary_cached = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1+planning-v1",
        commit_sha="sha-plan-1",
        output_dir=tmp_path,
        case_executor=_executor,
        stage="plan",
    )
    assert summary_cached.ran_cases == 0
    assert summary_cached.skipped_cached == 3

    store = load_eval_store(tmp_path / "results.json", dataset_name=dataset.dataset)
    agg = aggregate_model_metrics(
        dataset,
        list(store.results.values()),
        model="openai/gpt-oss-120b",
    )
    assert agg.plan_applicable_cases == 2
    assert agg.plan_valid_first_attempt_count == 1
    assert agg.plan_valid_after_repair_count == 2
    assert agg.plan_expected_files_hits_total == 2
    assert agg.plan_expected_files_total == 3
    assert agg.plan_allowed_commands_total == 2
    assert agg.plan_total_commands_total == 3
    assert agg.plan_total_llm_calls == 3
    assert agg.plan_total_tokens == 1200

    md = render_markdown_summary(dataset, store)
    assert f"## Plan Evaluation (`--stage plan`) — `{dataset.dataset}`" in md
    assert "50.0% (1/2)" in md
    assert "100.0% (2/2)" in md
    assert "66.7% (2/3)" in md


def _make_code_edits(retry_count: int) -> CodeEditsArtifactMetadata:
    return CodeEditsArtifactMetadata(
        edits=[
            FileEdit(
                path="src/app/slicing.py",
                operation="modify",
                replacements=[TextReplacement(old_text="return text[0]", new_text="return ''")],
            )
        ],
        summary="Fix slicing",
        modified_files=["src/app/slicing.py"],
        created_files=[],
        bytes_written=10,
        retry_count=retry_count,
        content_hash="e" * 64,
    )


def _make_code_diff(
    paths: list[str], insertions: int = 4, deletions: int = 1
) -> CodeDiffArtifactMetadata:
    return CodeDiffArtifactMetadata(
        base_sha="a" * 40,
        branch_name="agent/eval-1",
        files_changed=len(paths),
        insertions=insertions,
        deletions=deletions,
        files=[
            CodeDiffFileStat(path=p, insertions=insertions, deletions=deletions, status="modified")
            for p in paths
        ],
        diff_text="diff --git a/src/app/slicing.py b/src/app/slicing.py\n",
        truncated=False,
        content_hash="d" * 64,
    )


def _make_static_checks(*, passed: bool) -> StaticCheckReport:
    return StaticCheckReport(
        passed=passed,
        checks=[
            StaticCheckEntry(
                command="ruff check src/app/slicing.py",
                exit_code=0 if passed else 1,
                stdout="ok" if passed else "error",
                stderr="",
                duration_ms=10.0,
            )
        ],
        changed_python_files=["src/app/slicing.py"],
        content_hash="f" * 64,
    )


def test_score_case_code_tracks_retries_scope_and_diff_recall() -> None:
    case = EvalCase(
        id="c1-bug",
        issue_number=1,
        expected_outcome="investigated",
        expected_files=["src/app/slicing.py", "tests/test_slicing.py"],
    )
    first_try = score_case_code(
        case,
        plan_approved=True,
        code_edits=_make_code_edits(retry_count=0),
        code_diff=_make_code_diff(["src/app/slicing.py"]),
        static_checks=_make_static_checks(passed=True),
        coding_llm_calls=1,
        coding_tokens=500,
        sandbox_duration_ms=1200,
    )
    assert first_try.edits_applied_first_try is True
    assert first_try.edits_applied_after_retry is False
    assert first_try.expected_files_hits == 1
    assert first_try.expected_files_total == 2
    assert first_try.diff_expected_file_recall == 0.5
    assert first_try.static_checks_passed is True

    retried = score_case_code(
        case,
        plan_approved=True,
        code_edits=_make_code_edits(retry_count=1),
        code_diff=_make_code_diff(["src/app/slicing.py", "tests/test_slicing.py"]),
        static_checks=_make_static_checks(passed=False),
        coding_llm_calls=2,
        coding_tokens=900,
        sandbox_duration_ms=2100,
    )
    assert retried.edits_applied_first_try is False
    assert retried.edits_applied_after_retry is True
    assert retried.expected_files_hits == 2
    assert retried.diff_expected_file_recall == 1.0
    assert retried.static_checks_passed is False

    scoped_out = score_case_code(
        case,
        plan_approved=True,
        coding_failure_reason="SCOPE_VIOLATION",
        coding_llm_calls=1,
        coding_tokens=400,
        sandbox_duration_ms=700,
    )
    assert scoped_out.scope_violation is True
    assert scoped_out.edits_applied is False


@pytest.mark.asyncio
async def test_eval_stage_code_requires_explicit_approval_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset_path = tmp_path / "cases.json"
    dataset_path.write_text(
        json.dumps(
            {
                "dataset": "sample-eval-v1",
                "cases": [
                    {
                        "id": "c1-bug",
                        "issue_number": 1,
                        "expected_outcome": "investigated",
                        "expected_files": ["src/app/slicing.py"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("EVAL_REPO_FULL_NAME", "acme/sample")
    args = build_arg_parser().parse_args(
        ["--stage", "code", "--dataset", str(dataset_path), "--output-dir", str(tmp_path)]
    )
    assert args.allow_eval_plan_approval is False
    with pytest.raises(EvalConfigurationError, match="--allow-eval-plan-approval"):
        await _run_cli_live(args)

    with pytest.raises(EvalConfigurationError, match="--allow-eval-plan-approval"):
        await approve_eval_plan_programmatically(
            session_factory=None,  # type: ignore[arg-type]
            run_id=uuid.uuid4(),
            reviewer_id=uuid.uuid4(),
            allow_eval_plan_approval=False,
        )


@pytest.mark.asyncio
async def test_execute_evaluation_stage_code_caches_and_scores_with_denominators(
    tmp_path: Path,
) -> None:
    dataset = _make_dataset()
    calls: list[str] = []

    async def _executor(case: EvalCase, sha: str, model: str) -> PipelineCaseOutcome:
        calls.append(case.id)
        report = _make_report(
            outcome=case.expected_outcome,
            relevant_paths=case.expected_files or [],
            verified_flags=[True] if case.expected_files else [],
            model=model,
            commit_sha=sha,
        )
        if case.id == "c1-bug":
            return PipelineCaseOutcome(
                status="completed",
                commit_sha=sha,
                report=report,
                plan_metadata=_make_plan_meta(
                    files=["src/app/slicing.py", "tests/test_slicing.py"],
                    commands=["pytest tests/test_slicing.py"],
                ),
                plan_approved=True,
                code_edits_metadata=_make_code_edits(retry_count=0),
                code_diff_metadata=_make_code_diff(
                    ["src/app/slicing.py", "tests/test_slicing.py"], insertions=5, deletions=2
                ),
                static_check_report=_make_static_checks(passed=True),
                code_llm_calls=1,
                code_tokens=500,
                sandbox_duration_ms=1500,
                llm_calls=4,
                tokens=2000,
                latency_ms=250.0,
            )
        if case.id == "c3-oob":
            return PipelineCaseOutcome(
                status="failed",
                commit_sha=sha,
                report=report,
                plan_metadata=_make_plan_meta(
                    files=["src/app/other.py"],
                    commands=["pytest"],
                ),
                plan_approved=True,
                code_llm_calls=1,
                code_tokens=300,
                sandbox_duration_ms=900,
                coding_failure_reason="SCOPE_VIOLATION",
                failure_reason="SCOPE_VIOLATION",
                llm_calls=4,
                tokens=1400,
                latency_ms=180.0,
            )
        return PipelineCaseOutcome(
            status="completed",
            commit_sha=sha,
            report=report,
            llm_calls=1,
            tokens=300,
            latency_ms=60.0,
        )

    summary = await execute_evaluation(
        dataset=dataset,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1+planning-v1+coding-v1",
        commit_sha="sha-code-1",
        output_dir=tmp_path,
        case_executor=_executor,
        stage="code",
    )
    assert summary.ran_cases == 3
    assert calls == ["c1-bug", "c2-vague", "c3-oob"]

    store = load_eval_store(tmp_path / "results.json", dataset_name=dataset.dataset)
    agg = aggregate_model_metrics(
        dataset,
        list(store.results.values()),
        model="openai/gpt-oss-120b",
    )
    assert agg.code_applicable_cases == 2
    assert agg.code_approved_plan_cases == 2
    assert agg.code_edits_applied_first_try_count == 1
    assert agg.code_edits_applied_after_retry_count == 0
    assert agg.code_scope_violation_count == 1
    assert agg.code_expected_files_hits_total == 2
    assert agg.code_expected_files_total == 3
    assert agg.code_total_diff_files == 2
    assert agg.code_total_lines_added == 5
    assert agg.code_total_lines_removed == 2
    assert agg.code_static_checks_executed_count == 1
    assert agg.code_static_checks_passed_count == 1
    assert agg.code_total_llm_calls == 2
    assert agg.code_total_tokens == 800
    assert agg.code_total_sandbox_duration_ms == 2400

    md = render_markdown_summary(dataset, store)
    assert f"## Code Evaluation (`--stage code`) — `{dataset.dataset}`" in md
    assert "50.0% (1/2)" in md
    assert "66.7% (2/3)" in md
    assert "100.0% (1/1)" in md
