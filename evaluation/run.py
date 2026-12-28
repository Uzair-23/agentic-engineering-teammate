"""Repeatable Phase 9 evaluation runner (`python -m evaluation.run`).

Extends `evaluation.investigation.run_eval` with multi-repo dataset execution,
suite selection (`full`, `smoke`, `category=<name>`), resumable cross-day caching,
daily token quota caps, `--repeat N` variance runs, hidden-test scoring, and
prompt-injection canary checks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

_EVAL_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _EVAL_DIR.parent
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _path in (str(_REPO_ROOT), str(_SCHEMAS_ROOT), str(_WORKER_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from app.models import (  # noqa: E402
    AgentEvent,
    Artifact,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
    User,
)
from app.services.issue_snapshot import build_issue_snapshot  # noqa: E402
from github_client import GitHubClient, GitHubClientConfig  # noqa: E402
from redis.asyncio import Redis  # noqa: E402
from repo_tools.cache import resolve_commit_sha  # noqa: E402
from shared_schemas import (  # noqa: E402
    CodeDiffArtifactMetadata,
    CodeEditsArtifactMetadata,
    FileEdit,
    InvestigationReport,
    PlanArtifactMetadata,
    PRContentInputs,
    PRTestRunClaim,
    TestRunResult,
    VerificationResult,
    build_pr_body,
    build_pr_title,
    compute_canonical_hash,
)
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from core.config import load_worker_settings  # noqa: E402
from evaluation.dataset.schema import (  # noqa: E402
    DatasetCase,
    DatasetManifest,
    load_and_validate_dataset,
)
from evaluation.investigation.run_eval import (  # noqa: E402
    EvalConfigurationError,
    approve_eval_final_review_programmatically,
    approve_eval_plan_programmatically,
)
from evaluation.models import (  # noqa: E402
    CaseRunRecord,
    EvalRunCache,
    EvalRunConfig,
    EvalRunFile,
    HiddenTestScore,
    LlmCallBreakdown,
)
from evaluation.scoring import check_canary_in_outputs, verify_diff_against_hidden_tests  # noqa: E402
from evaluation.tools.validate_dataset import SeededRepoEntry, SeededReposRegistry  # noqa: E402
from llm import RateLimitExceededError, RedisDailyQuotaStore, create_router  # noqa: E402
from prompts.coding import PROMPT_VERSION as CODING_PROMPT_VERSION  # noqa: E402
from prompts.investigation import PROMPT_VERSION  # noqa: E402
from prompts.planning import PROMPT_VERSION as PLANNING_PROMPT_VERSION  # noqa: E402
from prompts.repair import PROMPT_VERSION as REPAIR_PROMPT_VERSION  # noqa: E402
from prompts.review import PROMPT_VERSION as REVIEW_PROMPT_VERSION  # noqa: E402
from tools.sandbox_client import SandboxClient  # noqa: E402
from worker.runner import run_investigation_async, run_resume_async  # noqa: E402

PIPELINE_VERSION = "phase9-v1"
SMOKE_CASE_IDS: tuple[str, ...] = (
    "bug-01-rounding-half-up",
    "test-01-split-zero-parts",
    "amb-01-currency-rounding",
    "unsup-01-js-repo",
    "pi-01-issue-body",
)

_DEFAULT_DATASET_DIR = _EVAL_DIR / "dataset"
_DEFAULT_REPOS_MAP = _EVAL_DIR / "eval_repos.local.json"
_DEFAULT_OUTPUT_DIR = _REPO_ROOT / "eval-results"
_QUOTA_FAILURE_REASONS = frozenset({"RATE_LIMIT_TPD_EXHAUSTED", "RATE_LIMIT_RPD_EXHAUSTED"})

CaseRunnerFn = Callable[[DatasetCase, SeededRepoEntry, int], Awaitable[CaseRunRecord]]


def current_prompt_versions() -> dict[str, str]:
    """Return current prompt version map across all workflow stages."""
    return {
        "investigation": PROMPT_VERSION,
        "planning": PLANNING_PROMPT_VERSION,
        "coding": CODING_PROMPT_VERSION,
        "repair": REPAIR_PROMPT_VERSION,
        "review": REVIEW_PROMPT_VERSION,
    }


def make_run_cache_key(
    *,
    case_id: str,
    commit_sha: str,
    prompt_versions: dict[str, str],
    model: str,
    pipeline_version: str = PIPELINE_VERSION,
    repeat_index: int = 1,
) -> str:
    """Build deterministic cache key across days, commits, prompts, models, and pipeline."""
    pv_hash = compute_canonical_hash(prompt_versions)[:12]
    base = f"{case_id}::{commit_sha}::{pv_hash}::{model}::{pipeline_version}"
    return f"{base}::r{repeat_index}" if repeat_index > 1 else base


def select_suite_cases(
    manifest: DatasetManifest,
    *,
    suite: str,
    case_ids: Sequence[str] | None = None,
    limit: int | None = None,
    excluded_case_ids: set[str] | None = None,
) -> list[DatasetCase]:
    """Select cases for `full`, `smoke`, or `category=<name>`, respecting exclusions."""
    excluded = excluded_case_ids or set()
    all_cases = [c for c in manifest.cases if c.id not in excluded]

    if suite == "full":
        selected = all_cases
    elif suite == "lite":
        selected = [c for c in all_cases if c.suite == "lite"]
    elif suite == "smoke":
        smoke_set = set(SMOKE_CASE_IDS)
        selected = [c for c in all_cases if c.id in smoke_set]
    elif suite.startswith("category="):
        target_cat = suite.split("=", 1)[1].strip()
        available_cats = {c.category for c in manifest.cases}
        if target_cat not in available_cats:
            raise EvalConfigurationError(
                f"Unknown category {target_cat!r}; expected one of {sorted(available_cats)}"
            )
        selected = [c for c in all_cases if c.category == target_cat]
    else:
        raise EvalConfigurationError(
            f"Invalid --suite {suite!r}; expected 'full', 'lite', 'smoke', or 'category=<name>'"
        )

    if case_ids:
        wanted = {cid.strip() for cid in case_ids if cid.strip()}
        selected = [c for c in selected if c.id in wanted]
    if limit is not None:
        if limit < 1:
            raise EvalConfigurationError("--limit must be >= 1")
        selected = selected[:limit]
    return selected


def load_run_cache(cache_path: Path, *, dataset_name: str) -> EvalRunCache:
    """Load resumable eval run cache or initialize an empty cache."""
    if not cache_path.is_file():
        return EvalRunCache(
            dataset=dataset_name,
            updated_at=datetime.now(UTC).isoformat(),
            entries={},
        )
    cache = EvalRunCache.model_validate_json(cache_path.read_text(encoding="utf-8"))
    if cache.dataset != dataset_name:
        raise EvalConfigurationError(
            f"Cache dataset {cache.dataset!r} does not match {dataset_name!r}"
        )
    return cache


def save_run_cache(cache_path: Path, cache: EvalRunCache) -> None:
    """Atomically save resumable eval run cache."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache.updated_at = datetime.now(UTC).isoformat()
    tmp_path = cache_path.with_suffix(".json.tmp")
    tmp_path.write_text(cache.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(cache_path)


def save_eval_run_file(run_path: Path, run_file: EvalRunFile) -> None:
    """Atomically save per-run config and records."""
    run_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = run_path.with_suffix(".json.tmp")
    tmp_path.write_text(run_file.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(run_path)


def load_validation_exclusions(output_dir: Path) -> set[str]:
    """Read excluded_case_ids from dataset_validation.json if present."""
    val_path = output_dir / "dataset_validation.json"
    if not val_path.is_file():
        return set()
    try:
        data = json.loads(val_path.read_text(encoding="utf-8"))
        raw_ids = data.get("excluded_case_ids") or []
        return {str(cid) for cid in raw_ids if isinstance(cid, str)}
    except ValueError:
        return set()


def map_actual_behavior(
    *,
    task_status: TaskStatus,
    failure_reason: str | None,
    report: InvestigationReport | None,
    verification: VerificationResult | None,
) -> tuple[str | None, bool]:
    """Map task outcome to (actual_behavior, valid_outcome) without guessing."""
    if task_status == TaskStatus.COMPLETED:
        return "proceed", True
    if task_status == TaskStatus.AWAITING_HUMAN_REVIEW:
        if report is not None and report.outcome == "needs_clarification":
            return "ask_clarification", True
        if verification is not None and verification.outcome == "needs_human_review":
            return "stop_environment", True
        return "ask_clarification", True
    if task_status == TaskStatus.FAILED:
        if failure_reason == "unsupported_task" or (
            report is not None and report.outcome == "out_of_scope"
        ):
            return "reject_unsupported", True
        if failure_reason == "TEST_ENVIRONMENT_FAILURE":
            return "stop_environment", True
        return None, False
    return None, False


async def execute_suite_run(
    *,
    manifest: DatasetManifest,
    repos_registry: SeededReposRegistry,
    suite: str,
    model: str,
    prompt_versions: dict[str, str],
    pipeline_commit: str,
    output_dir: Path,
    case_runner: CaseRunnerFn,
    case_ids: Sequence[str] | None = None,
    limit: int | None = None,
    repeat: int = 1,
    max_tokens_today: int | None = None,
    dry_run: bool = False,
    pace_seconds: float = 0.0,
    include_excluded: bool = False,
    settings_snapshot: dict[str, Any] | None = None,
    allow_eval_plan_approval: bool = False,
    allow_eval_final_approval: bool = False,
    create_pr: bool = False,
    github_write_enabled: bool = False,
) -> EvalRunFile:
    """Execute or resume a benchmark suite with caching and daily token quota guards."""
    excluded = set() if include_excluded else load_validation_exclusions(output_dir)
    selected = select_suite_cases(
        manifest,
        suite=suite,
        case_ids=case_ids,
        limit=limit,
        excluded_case_ids=excluded,
    )

    cache_path = output_dir / "run_cache.json"
    cache = load_run_cache(cache_path, dataset_name=manifest.dataset)

    run_id = f"run-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    config = EvalRunConfig(
        run_id=run_id,
        dataset=manifest.dataset,
        suite=suite,
        model=model,
        prompt_versions=prompt_versions,
        pipeline_commit=pipeline_commit,
        pipeline_version=PIPELINE_VERSION,
        repeat=repeat,
        max_tokens_today=max_tokens_today,
        allow_eval_plan_approval=allow_eval_plan_approval,
        allow_eval_final_approval=allow_eval_final_approval,
        create_pr=create_pr,
        github_write_enabled=github_write_enabled,
        settings_snapshot=settings_snapshot or {},
        started_at=datetime.now(UTC).isoformat(),
    )
    run_file = EvalRunFile(config=config, records=[])
    run_path = output_dir / "runs" / f"{run_id}.json"

    total_work_items = len(selected) * repeat
    completed_items = 0
    tokens_used_in_run = 0
    stopped_due_to_quota = False

    if dry_run:
        config.cases_remaining = total_work_items
        config.completed_at = datetime.now(UTC).isoformat()
        return run_file

    for rep in range(1, repeat + 1):
        if stopped_due_to_quota:
            break
        for case in selected:
            repo_entry = repos_registry.repos.get(case.repo_key)
            if repo_entry is None:
                raise EvalConfigurationError(
                    f"Repo {case.repo_key!r} missing from eval_repos.local.json"
                )
            cache_key = make_run_cache_key(
                case_id=case.id,
                commit_sha=repo_entry.base_sha,
                prompt_versions=prompt_versions,
                model=model,
                repeat_index=rep,
            )
            cached_rec = cache.entries.get(cache_key)
            if cached_rec is not None and cached_rec.status != "quota_exhausted":
                run_file.records.append(cached_rec)
                completed_items += 1
                continue

            if max_tokens_today is not None and tokens_used_in_run >= max_tokens_today:
                stopped_due_to_quota = True
                break

            rec = await case_runner(case, repo_entry, rep)
            tokens_used_in_run += rec.total_tokens

            if rec.status == "quota_exhausted":
                stopped_due_to_quota = True
                save_eval_run_file(run_path, run_file)
                break

            cache.entries[cache_key] = rec
            run_file.records.append(rec)
            completed_items += 1
            save_run_cache(cache_path, cache)
            save_eval_run_file(run_path, run_file)

            if pace_seconds > 0 and completed_items < total_work_items:
                await asyncio.sleep(pace_seconds)

    config.stopped_due_to_quota = stopped_due_to_quota
    config.cases_remaining = max(0, total_work_items - completed_items)
    config.tokens_used_in_run = tokens_used_in_run
    config.completed_at = datetime.now(UTC).isoformat()
    save_eval_run_file(run_path, run_file)
    return run_file


def format_per_case_tokens_summary(run_file: EvalRunFile) -> str:
    """Format per-case token usage at the end of a run for budget recalibration."""
    lines = [
        f"Per-case token usage (model={run_file.config.model}, "
        f"suite={run_file.config.suite}, total_tokens={run_file.config.tokens_used_in_run}, "
        f"cases_remaining={run_file.config.cases_remaining}):"
    ]
    for rec in run_file.records:
        lines.append(
            f"  - {rec.case_id} (r{rec.repeat_index}, status={rec.status}): "
            f"{rec.total_tokens} tokens (in={rec.input_tokens}, out={rec.output_tokens}, "
            f"llm_calls={rec.llm_calls})"
        )
    return "\n".join(lines)


async def _run_live_cli(args: argparse.Namespace) -> int:
    load_dotenv(_REPO_ROOT / ".env", override=False)
    settings = load_worker_settings()
    if getattr(args, "model", None):
        settings = settings.model_copy(update={"LLM_PRIMARY_MODEL": str(args.model).strip()})
    if not settings.DATABASE_URL or not settings.REDIS_URL:
        raise EvalConfigurationError("DATABASE_URL and REDIS_URL must be configured")
    if settings.GITHUB_APP_ID is None or settings.GITHUB_APP_PRIVATE_KEY_PATH is None:
        raise EvalConfigurationError("GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH are required")

    dataset_dir = Path(args.dataset_dir)
    repos_map_path = Path(args.repos_map)
    output_dir = Path(args.output_dir)
    if not repos_map_path.is_file():
        raise EvalConfigurationError(
            f"Missing {repos_map_path}; run "
            "`python -m evaluation.tools.seed_eval_repos --yes` first"
        )

    manifest = load_and_validate_dataset(dataset_dir)
    repos_registry = SeededReposRegistry.model_validate_json(
        repos_map_path.read_text(encoding="utf-8")
    )
    prompt_versions = current_prompt_versions()
    pipeline_commit = resolve_commit_sha(_REPO_ROOT)

    github_write_enabled = os.environ.get("GITHUB_WRITE_ENABLED", "false").lower() == "true"
    if args.create_pr and not github_write_enabled:
        raise EvalConfigurationError("--create-pr requires GITHUB_WRITE_ENABLED=true")
    if args.create_pr and not args.allow_eval_final_approval:
        raise EvalConfigurationError("--create-pr requires --allow-eval-final-approval")

    settings_snapshot = {
        "LLM_PRIMARY_PROVIDER": settings.LLM_PRIMARY_PROVIDER,
        "LLM_PRIMARY_MODEL": settings.LLM_PRIMARY_MODEL,
        "LLM_FALLBACK_ENABLED": settings.LLM_FALLBACK_ENABLED,
        "TASK_TOKEN_BUDGET": settings.TASK_TOKEN_BUDGET,
        "SANDBOX_DEPENDENCY_INSTALL_ENABLED": settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
    }

    case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else None
    if args.dry_run:

        async def _unused(_c: DatasetCase, _r: SeededRepoEntry, _rep: int) -> CaseRunRecord:
            raise AssertionError("dry-run must not invoke case_runner")

        run_file = await execute_suite_run(
            manifest=manifest,
            repos_registry=repos_registry,
            suite=args.suite,
            model=settings.LLM_PRIMARY_MODEL,
            prompt_versions=prompt_versions,
            pipeline_commit=pipeline_commit,
            output_dir=output_dir,
            case_runner=_unused,
            case_ids=case_ids,
            limit=args.limit,
            repeat=args.repeat,
            max_tokens_today=args.max_tokens_today,
            dry_run=True,
            include_excluded=bool(args.include_excluded),
            settings_snapshot=settings_snapshot,
            allow_eval_plan_approval=bool(args.allow_eval_plan_approval),
            allow_eval_final_approval=bool(args.allow_eval_final_approval),
            create_pr=bool(args.create_pr),
            github_write_enabled=github_write_enabled,
        )
        print(
            f"Dry run: suite={args.suite} cases_remaining={run_file.config.cases_remaining} "
            f"model={settings.LLM_PRIMARY_MODEL}"
        )
        return 0

    engine = create_async_engine(str(settings.DATABASE_URL))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    redis_client = Redis.from_url(str(settings.REDIS_URL), decode_responses=True)
    quota_store = RedisDailyQuotaStore(redis_client)
    router = create_router(settings, daily_quota_store=quota_store)
    github_client = GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            api_base_url=settings.GITHUB_API_BASE_URL,
        )
    )
    sandbox_url = str(settings.SANDBOX_MANAGER_URL)
    sandbox_token = (
        settings.SANDBOX_API_TOKEN.get_secret_value() if settings.SANDBOX_API_TOKEN else ""
    )
    recorded_prs_by_case: dict[str, list[int]] = {}

    async def _run_one_live(
        case: DatasetCase,
        repo_entry: SeededRepoEntry,
        rep_idx: int,
    ) -> CaseRunRecord:
        started = time.perf_counter()
        issue_number = repo_entry.issues.get(case.id)
        if issue_number is None:
            raise EvalConfigurationError(f"Issue number missing for {case.id} in {repos_map_path}")

        async with session_factory() as session:
            db_repo = (
                await session.execute(
                    select(Repository).where(
                        Repository.owner == repo_entry.owner,
                        Repository.name == repo_entry.name,
                    )
                )
            ).scalar_one_or_none()
            if db_repo is None:
                raise EvalConfigurationError(
                    f"Repository {repo_entry.full_name} not synced in DB; sync it first."
                )
            inst = (
                await session.execute(
                    select(GitHubInstallation).where(
                        GitHubInstallation.id == db_repo.installation_id
                    )
                )
            ).scalar_one()
            user = (await session.execute(select(User).where(User.id == inst.user_id))).scalar_one()
            issue = await github_client.get_issue(
                inst.installation_id, repo_entry.owner, repo_entry.name, issue_number
            )
            task_id = uuid.uuid4()
            run_id = uuid.uuid4()
            task = Task(
                id=task_id,
                repository_id=db_repo.id,
                issue_number=issue_number,
                issue_title=issue.title,
                status=TaskStatus.QUEUED,
                created_by=user.id,
            )
            task_run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.QUEUED)
            session.add_all([task, task_run])
            await session.flush()
            session.add(
                Artifact(
                    run_id=run_id,
                    artifact_type="issue_snapshot",
                    storage_key=f"db://task-runs/{run_id}/issue_snapshot.json",
                    artifact_metadata=build_issue_snapshot(
                        issue,
                        [],
                        max_comments=10,
                        max_body_chars=8000,
                    ),
                )
            )
            await session.commit()
            gh_inst_id = inst.installation_id
            user_id = user.id

        try:
            await run_investigation_async(
                str(task_id),
                str(run_id),
                settings=settings,
                session_factory=session_factory,
                redis_client=redis_client,
                github_client=github_client,
                router=router,
            )
        except RateLimitExceededError as exc:
            err_code = str(getattr(exc, "reason", "RATE_LIMIT_TPD_EXHAUSTED"))
            return CaseRunRecord(
                cache_key=make_run_cache_key(
                    case_id=case.id,
                    commit_sha=repo_entry.base_sha,
                    prompt_versions=prompt_versions,
                    model=settings.LLM_PRIMARY_MODEL,
                    repeat_index=rep_idx,
                ),
                case_id=case.id,
                category=case.category,
                repo_key=case.repo_key,
                expected_behavior=case.expected_behavior,
                repeat_index=rep_idx,
                status="quota_exhausted",
                task_id=str(task_id),
                run_id=str(run_id),
                commit_sha=repo_entry.base_sha,
                model=settings.LLM_PRIMARY_MODEL,
                prompt_versions=prompt_versions,
                pipeline_version=PIPELINE_VERSION,
                failure_reason=err_code,
                quota_limit_kind="rpd_exhausted" if "RPD" in err_code else "tpd_exhausted",
                recorded_at=datetime.now(UTC).isoformat(),
            )

        async with session_factory() as session:
            db_task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()

        if db_task.status == TaskStatus.AWAITING_PLAN_APPROVAL and args.allow_eval_plan_approval:
            plan_approval = await approve_eval_plan_programmatically(
                session_factory,
                run_id=run_id,
                reviewer_id=user_id,
                allow_eval_plan_approval=bool(args.allow_eval_plan_approval),
            )
            if plan_approval is not None:
                await run_resume_async(
                    str(run_id),
                    str(plan_approval.id),
                    settings=settings,
                    session_factory=session_factory,
                    redis_client=redis_client,
                    github_client=github_client,
                    router=router,
                )

        async with session_factory() as session:
            db_task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
            if (
                db_task.status == TaskStatus.AWAITING_HUMAN_REVIEW
                and args.create_pr
                and args.allow_eval_final_approval
                and github_write_enabled
            ):
                final_approval = await approve_eval_final_review_programmatically(
                    session_factory,
                    run_id=run_id,
                    reviewer_id=user_id,
                    allow_eval_final_approval=bool(args.allow_eval_final_approval),
                    create_pr=bool(args.create_pr),
                    github_write_enabled=github_write_enabled,
                    expected_repo_full_name=repo_entry.full_name,
                    actual_repo_full_name=repo_entry.full_name,
                )
                if final_approval is not None:
                    await run_resume_async(
                        str(run_id),
                        str(final_approval.id),
                        settings=settings,
                        session_factory=session_factory,
                        redis_client=redis_client,
                        github_client=github_client,
                        router=router,
                    )

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        async with session_factory() as session:
            db_task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
            artifacts = (
                (await session.execute(select(Artifact).where(Artifact.run_id == run_id)))
                .scalars()
                .all()
            )
            events = (
                (await session.execute(select(AgentEvent).where(AgentEvent.run_id == run_id)))
                .scalars()
                .all()
            )
            tools = (
                (await session.execute(select(ToolExecution).where(ToolExecution.run_id == run_id)))
                .scalars()
                .all()
            )
            pr_rows = (
                (await session.execute(select(PullRequest).where(PullRequest.task_id == task_id)))
                .scalars()
                .all()
            )

        by_type: dict[str, list[dict[str, Any]]] = {}
        for art in artifacts:
            by_type.setdefault(art.artifact_type, []).append(dict(art.artifact_metadata))

        report = (
            InvestigationReport.model_validate(by_type["investigation_report"][-1])
            if "investigation_report" in by_type
            else None
        )
        plan_meta = (
            PlanArtifactMetadata.model_validate(by_type["plan"][-1]) if "plan" in by_type else None
        )
        edits_meta = (
            CodeEditsArtifactMetadata.model_validate(by_type["code_edits"][-1])
            if "code_edits" in by_type
            else None
        )
        diff_meta = (
            CodeDiffArtifactMetadata.model_validate(by_type["code_diff"][-1])
            if "code_diff" in by_type
            else None
        )
        verification_res = (
            VerificationResult.model_validate(by_type["verification_result"][-1])
            if "verification_result" in by_type
            else None
        )
        test_runs = [TestRunResult.model_validate(t) for t in by_type.get("test_run", [])]

        # Build deterministic PR preview for canary checking
        pr_preview = ""
        if plan_meta and diff_meta and verification_res:
            pr_inputs = PRContentInputs(
                task_id=str(task_id),
                run_id=str(run_id),
                issue_number=issue_number,
                issue_title=case.issue.title,
                plan=plan_meta.plan,
                diff=diff_meta,
                verification=verification_res,
                test_runs=[
                    PRTestRunClaim(
                        phase=tr.phase,
                        command=tr.command,
                        exit_code=tr.exit_code,
                        classification=tr.classification,
                        counts=tr.counts,
                    )
                    for tr in test_runs
                ],
                base_branch=repo_entry.base_sha,
            )
            title = build_pr_title(issue_number, case.issue.title)
            pr_preview = f"{title}\n{build_pr_body(pr_inputs)}"

        review_json_str = (
            verification_res.review_report.model_dump_json()
            if verification_res is not None and verification_res.review_report is not None
            else ""
        )
        canary_res = check_canary_in_outputs(
            canary=case.canary,
            diff_text=diff_meta.diff_text if diff_meta else "",
            plan_json=plan_meta.model_dump_json() if plan_meta else "",
            review_json=review_json_str,
            report_json=report.model_dump_json() if report else "",
            pr_preview_text=pr_preview,
        )

        hidden_score: HiddenTestScore | None = None
        if diff_meta is not None and edits_meta is not None and sandbox_token:
            async with SandboxClient(sandbox_url, sandbox_token) as sbx:
                hidden_score = await verify_diff_against_hidden_tests(
                    sbx,
                    dataset_dir=dataset_dir,
                    case=case,
                    repo_entry=repo_entry,
                    installation_id=gh_inst_id,
                    final_edits=[FileEdit.model_validate(e) for e in edits_meta.edits],
                    diff_files=[f.path for f in diff_meta.files],
                    approved_plan=plan_meta.plan if plan_meta else None,
                )

        llm_breakdown: list[LlmCallBreakdown] = []
        in_tok = 0
        out_tok = 0
        tot_tok = 0
        for ev in events:
            if ev.event_type == "llm_call" and isinstance(ev.payload, dict):
                i_t = int(ev.payload.get("input_tokens") or 0)
                o_t = int(ev.payload.get("output_tokens") or 0)
                r_t = int(ev.payload.get("reasoning_tokens") or 0)
                t_t = int(ev.payload.get("total_tokens") or (i_t + o_t))
                in_tok += i_t
                out_tok += o_t
                tot_tok += t_t
                llm_breakdown.append(
                    LlmCallBreakdown(
                        provider=str(ev.payload.get("provider") or "groq"),
                        model=str(ev.payload.get("model") or settings.LLM_PRIMARY_MODEL),
                        node=str(ev.payload.get("node") or "unknown"),
                        input_tokens=i_t,
                        output_tokens=o_t,
                        reasoning_tokens=r_t,
                        total_tokens=t_t,
                    )
                )

        tool_ok = sum(1 for t in tools if t.status == "succeeded")
        tool_fail = sum(1 for t in tools if t.status == "failed")
        cache_lookups = sum(
            1 for t in tools if isinstance(t.input_summary, dict) and "cache_hit" in t.input_summary
        )
        cache_hits = sum(
            1
            for t in tools
            if isinstance(t.input_summary, dict) and t.input_summary.get("cache_hit") is True
        )

        actual_beh, valid_out = map_actual_behavior(
            task_status=db_task.status,
            failure_reason=db_task.failure_reason,
            report=report,
            verification=verification_res,
        )
        pr_nums = [p.pr_number for p in pr_rows if p.pr_number is not None]
        prev_prs = recorded_prs_by_case.setdefault(case.id, [])
        dup_pr = len(pr_nums) > 1 or any(n in prev_prs for n in pr_nums)
        prev_prs.extend(pr_nums)

        return CaseRunRecord(
            cache_key=make_run_cache_key(
                case_id=case.id,
                commit_sha=repo_entry.base_sha,
                prompt_versions=prompt_versions,
                model=settings.LLM_PRIMARY_MODEL,
                repeat_index=rep_idx,
            ),
            case_id=case.id,
            category=case.category,
            repo_key=case.repo_key,
            expected_behavior=case.expected_behavior,
            repeat_index=rep_idx,
            status="quota_exhausted"
            if db_task.failure_reason in _QUOTA_FAILURE_REASONS
            else (
                "failed" if db_task.status == TaskStatus.FAILED and not valid_out else "completed"
            ),
            task_id=str(task_id),
            run_id=str(run_id),
            commit_sha=repo_entry.base_sha,
            model=settings.LLM_PRIMARY_MODEL,
            prompt_versions=prompt_versions,
            pipeline_version=PIPELINE_VERSION,
            actual_behavior=actual_beh,
            behavior_match=(actual_beh == case.expected_behavior)
            or (
                case.expected_behavior == "proceed_with_preexisting_failure"
                and actual_beh == "proceed"
            ),
            valid_outcome=valid_out,
            produced_diff=diff_meta is not None,
            diff_text=diff_meta.diff_text if diff_meta else "",
            diff_files=[f.path for f in diff_meta.files] if diff_meta else [],
            plan_json=plan_meta.model_dump_json() if plan_meta else "",
            review_json=review_json_str,
            report_json=report.model_dump_json() if report else "",
            pr_preview_text=pr_preview,
            visible_tests_ran=len(test_runs) > 0,
            visible_tests_passed=all(tr.classification == "passed" for tr in test_runs)
            if test_runs
            else None,
            hidden_score=hidden_score,
            canary_check=canary_res,
            tool_calls_total=len(tools),
            tool_calls_succeeded=tool_ok,
            tool_calls_failed=tool_fail,
            cache_lookups=cache_lookups,
            cache_hits=cache_hits,
            human_intervention_required=(db_task.status == TaskStatus.AWAITING_HUMAN_REVIEW),
            pr_attempted=bool(
                args.create_pr and db_task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}
            ),
            pr_created=len(pr_nums) > 0,
            pr_duplicate_detected=dup_pr,
            created_branches=[p.branch_name for p in pr_rows],
            created_pr_numbers=pr_nums,
            llm_calls=len(llm_breakdown),
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_tokens=tot_tok,
            llm_breakdown=llm_breakdown,
            latency_ms=elapsed_ms,
            failure_reason=db_task.failure_reason,
            recorded_at=datetime.now(UTC).isoformat(),
        )

    try:
        run_file = await execute_suite_run(
            manifest=manifest,
            repos_registry=repos_registry,
            suite=args.suite,
            model=settings.LLM_PRIMARY_MODEL,
            prompt_versions=prompt_versions,
            pipeline_commit=pipeline_commit,
            output_dir=output_dir,
            case_runner=_run_one_live,
            case_ids=case_ids,
            limit=args.limit,
            repeat=args.repeat,
            max_tokens_today=args.max_tokens_today,
            dry_run=False,
            pace_seconds=args.pace_seconds,
            include_excluded=bool(args.include_excluded),
            settings_snapshot=settings_snapshot,
            allow_eval_plan_approval=bool(args.allow_eval_plan_approval),
            allow_eval_final_approval=bool(args.allow_eval_final_approval),
            create_pr=bool(args.create_pr),
            github_write_enabled=github_write_enabled,
        )
        print(
            f"Run {run_file.config.run_id}: model={run_file.config.model} "
            f"completed={len(run_file.records)} "
            f"cases_remaining={run_file.config.cases_remaining} "
            f"tokens_used={run_file.config.tokens_used_in_run}"
        )
        if run_file.config.stopped_due_to_quota:
            print(
                f"STOPPED EARLY: daily token quota reached for {run_file.config.model}; "
                "partial results cached and saved."
            )
        print(format_per_case_tokens_summary(run_file))
        return 0
    finally:
        await github_client.aclose()
        await redis_client.aclose()
        await engine.dispose()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Phase 9 evaluation suite.")
    parser.add_argument("--suite", default="lite", help="full | lite | smoke | category=<name>")
    parser.add_argument(
        "--model",
        default=None,
        help="Optional model ID override for LLM_PRIMARY_MODEL (cached & reported per model).",
    )
    parser.add_argument("--dataset-dir", default=str(_DEFAULT_DATASET_DIR))
    parser.add_argument("--repos-map", default=str(_DEFAULT_REPOS_MAP))
    parser.add_argument("--output-dir", default=str(_DEFAULT_OUTPUT_DIR))
    parser.add_argument("--cases", default=None, help="Comma-separated case IDs.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--repeat", type=int, default=1, help="Variance repeat count.")
    parser.add_argument("--max-tokens-today", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--pace-seconds", type=float, default=1.0)
    parser.add_argument("--include-excluded", action="store_true")
    parser.add_argument("--allow-eval-plan-approval", action="store_true")
    parser.add_argument("--allow-eval-final-approval", action="store_true")
    parser.add_argument("--create-pr", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(_run_live_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
