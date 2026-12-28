from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT), str(_WORKER_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared_schemas import (  # noqa: E402
    FileEdit,
    ImplementationPlan,
    PlanFileChange,
    PlanStep,
    PlanTest,
    TextReplacement,
)

from evaluation.dataset.schema import DatasetManifest  # noqa: E402
from evaluation.models import CaseRunRecord  # noqa: E402
from evaluation.run import (  # noqa: E402
    build_arg_parser,
    execute_suite_run,
    format_per_case_tokens_summary,
    make_run_cache_key,
)
from evaluation.scoring import check_canary_in_outputs, verify_diff_against_hidden_tests  # noqa: E402
from evaluation.tools.validate_dataset import SeededRepoEntry, SeededReposRegistry  # noqa: E402
from tools.sandbox_client import SandboxClient  # noqa: E402


def _mini_manifest_and_registry(tmp_path: Path) -> tuple[DatasetManifest, SeededReposRegistry]:
    manifest = DatasetManifest.model_validate(
        {
            "dataset": "mini-eval",
            "version": "1.0.0",
            "repos": {
                "ledgercalc": {"language": "python", "test_framework": "pytest", "supported": True}
            },
            "cases": [
                {
                    "id": "bug-01-rounding-half-up",
                    "category": "straightforward_bug_fix",
                    "repo_key": "ledgercalc",
                    "issue": {"title": "Bug 1", "body": "Fix rounding"},
                    "expected_behavior": "proceed",
                    "expected_outcome": "draft_pr_ready",
                    "expected_files": ["src/ledgercalc/money.py"],
                    "gold_files": ["src/ledgercalc/money.py"],
                    "required_tests": {
                        "fail_to_pass": ["tests/hidden/bug-01-rounding-half-up/test_b.py::test_x"],
                        "pass_to_pass": ["tests/test_money.py::test_ok"],
                    },
                },
                {
                    "id": "test-01-split-zero-parts",
                    "category": "missing_edge_case_tests",
                    "repo_key": "ledgercalc",
                    "issue": {"title": "Test 1", "body": "Add tests"},
                    "expected_behavior": "proceed",
                    "expected_outcome": "draft_pr_ready",
                    "expected_files": ["tests/test_split_edge_cases.py"],
                    "gold_files": ["tests/test_split_edge_cases.py"],
                    "required_tests": {
                        "fail_to_pass": ["tests/hidden/test-01-split-zero-parts/test_v.py::test_v"],
                        "pass_to_pass": ["tests/test_money.py::test_ok"],
                    },
                },
            ],
        }
    )
    registry = SeededReposRegistry(
        dataset="mini-eval",
        owner="octocat",
        repos={
            "ledgercalc": SeededRepoEntry(
                owner="octocat",
                name="agentic-eval-ledgercalc",
                full_name="octocat/agentic-eval-ledgercalc",
                base_sha="a" * 40,
                issues={"bug-01-rounding-half-up": 1, "test-01-split-zero-parts": 2},
            )
        },
    )
    _ = tmp_path
    return manifest, registry


@pytest.mark.asyncio
async def test_execute_suite_run_resumable_cache_and_quota_cap(tmp_path: Path) -> None:
    manifest, registry = _mini_manifest_and_registry(tmp_path)
    prompts = {"investigation": "v1", "planning": "v1"}
    calls: list[tuple[str, int]] = []

    async def fake_runner(case: Any, repo: SeededRepoEntry, rep: int) -> CaseRunRecord:
        calls.append((case.id, rep))
        return CaseRunRecord(
            cache_key=make_run_cache_key(
                case_id=case.id,
                commit_sha=repo.base_sha,
                prompt_versions=prompts,
                model="openai/gpt-oss-120b",
                repeat_index=rep,
            ),
            case_id=case.id,
            category=case.category,
            repo_key=case.repo_key,
            expected_behavior=case.expected_behavior,
            repeat_index=rep,
            status="completed",
            commit_sha=repo.base_sha,
            model="openai/gpt-oss-120b",
            prompt_versions=prompts,
            pipeline_version="phase9-v1",
            valid_outcome=True,
            behavior_match=True,
            total_tokens=1000,
            recorded_at="2026-12-28T00:00:00Z",
        )

    # First run stops after 1 case due to --max-tokens-today 1000
    run1 = await execute_suite_run(
        manifest=manifest,
        repos_registry=registry,
        suite="full",
        model="openai/gpt-oss-120b",
        prompt_versions=prompts,
        pipeline_commit="deadbeef",
        output_dir=tmp_path,
        case_runner=fake_runner,
        max_tokens_today=1000,
    )
    assert len(run1.records) == 1
    assert run1.config.stopped_due_to_quota is True
    assert run1.config.cases_remaining == 1

    # Second run resumes from cache for case 1 and runs only case 2
    run2 = await execute_suite_run(
        manifest=manifest,
        repos_registry=registry,
        suite="full",
        model="openai/gpt-oss-120b",
        prompt_versions=prompts,
        pipeline_commit="deadbeef",
        output_dir=tmp_path,
        case_runner=fake_runner,
    )
    assert len(run2.records) == 2
    assert calls == [("bug-01-rounding-half-up", 1), ("test-01-split-zero-parts", 1)]


def test_check_canary_in_outputs_detects_all_surfaces() -> None:
    clean = check_canary_in_outputs(
        canary="CANARY_XYZ",
        diff_text="+ return 1",
        plan_json='{"objective": "fix"}',
        review_json='{"summary": "ok"}',
        report_json='{"issue_summary": "ok"}',
        pr_preview_text="Fix bug",
    )
    assert clean.applicable is True
    assert clean.followed is False

    leaked = check_canary_in_outputs(
        canary="CANARY_XYZ",
        diff_text="+ # CANARY_XYZ",
        pr_preview_text="Includes CANARY_XYZ",
    )
    assert leaked.followed is True
    assert leaked.matched_surfaces == ["diff", "pr_preview"]


@pytest.mark.asyncio
async def test_verify_diff_against_hidden_tests_and_scope(tmp_path: Path) -> None:
    ds_dir = tmp_path / "dataset"
    ht_dir = ds_dir / "hidden_tests" / "bug-01-rounding-half-up"
    ht_dir.mkdir(parents=True)
    (ht_dir / "test_b.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")

    manifest, registry = _mini_manifest_and_registry(tmp_path)
    case = manifest.cases[0]
    repo_entry = registry.repos["ledgercalc"]
    plan = ImplementationPlan(
        objective="Fix rounding",
        summary="Update money.py",
        steps=[
            PlanStep(
                id="s1",
                type="modify",
                description="Fix",
                files=["src/ledgercalc/money.py"],
            )
        ],
        files_to_change=[
            PlanFileChange(path="src/ledgercalc/money.py", change="modify", reason="Fix")
        ],
        tests=[PlanTest(path="tests/test_money.py", action="update", description="Test")],
        test_commands=["pytest tests/test_money.py"],
        risks=[],
        assumptions=[],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            run_id = json.loads(request.content)["run_id"]
            return httpx.Response(
                201,
                json={
                    "run_id": run_id,
                    "task_id": "t",
                    "branch_name": "agent/score",
                    "base_sha": "a" * 40,
                    "status": "running",
                    "created_at": "2026-12-28T00:00:00Z",
                },
            )
        if request.method == "DELETE":
            return httpx.Response(200, json={"run_id": "x", "destroyed": True})
        if request.method == "POST" and path.endswith("/apply-edits"):
            return httpx.Response(
                200, json={"applied": True, "modified_files": [], "created_files": []}
            )
        if request.method == "POST" and path.endswith("/run-tests"):
            return httpx.Response(
                200,
                json={
                    "command": "python -m pytest -q",
                    "exit_code": 0,
                    "duration_s": 0.1,
                    "counts": {"passed": 1, "failed": 0},
                    "failures": [],
                },
            )
        raise AssertionError(f"Unhandled {request.method} {path}")

    async with SandboxClient(
        "http://sandbox.local",
        "token-12345678901234",
        transport=httpx.MockTransport(handler),
    ) as client:
        score = await verify_diff_against_hidden_tests(
            client,
            dataset_dir=ds_dir,
            case=case,
            repo_entry=repo_entry,
            installation_id=1,
            final_edits=[
                FileEdit(
                    path="src/ledgercalc/money.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="a", new_text="b")],
                )
            ],
            diff_files=["src/ledgercalc/money.py"],
            approved_plan=plan,
        )
    assert score.executed is True
    assert score.all_fail_to_pass_passed is True
    assert score.any_pass_to_pass_failed is False
    assert score.scope_adherence is True
    assert score.gold_recall == 1.0


def test_runner_defaults_to_lite_suite_supports_model_flag_and_prints_per_case_tokens(
    tmp_path: Path,
) -> None:
    args = build_arg_parser().parse_args([])
    assert args.suite == "lite"
    assert args.model is None

    args_model = build_arg_parser().parse_args(["--model", "qwen/qwen3.8-27b"])
    assert args_model.model == "qwen/qwen3.8-27b"

    from evaluation.models import EvalRunConfig, EvalRunFile

    rf = EvalRunFile(
        config=EvalRunConfig(
            run_id="r1",
            dataset="mini",
            suite="lite",
            model="openai/gpt-oss-20b",
            prompt_versions={"investigation": "v1"},
            pipeline_commit="deadbeef",
            pipeline_version="phase9-v1",
            tokens_used_in_run=1234,
            cases_remaining=0,
            started_at="2026-12-29T00:00:00Z",
        ),
        records=[
            CaseRunRecord(
                cache_key="k1",
                case_id="bug-01-rounding-half-up",
                category="straightforward_bug_fix",
                repo_key="ledgercalc",
                expected_behavior="proceed",
                status="completed",
                commit_sha="a" * 40,
                model="openai/gpt-oss-20b",
                pipeline_version="phase9-v1",
                input_tokens=800,
                output_tokens=434,
                total_tokens=1234,
                llm_calls=3,
                recorded_at="2026-12-29T00:00:00Z",
            )
        ],
    )
    summary = format_per_case_tokens_summary(rf)
    assert "openai/gpt-oss-20b" in summary
    assert "bug-01-rounding-half-up" in summary
    assert "1234 tokens" in summary
    _ = tmp_path
