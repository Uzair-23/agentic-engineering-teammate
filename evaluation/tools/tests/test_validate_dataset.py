from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT), str(_WORKER_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.tools.validate_dataset import validate_dataset_async  # noqa: E402


def _write_validation_fixture(tmp_path: Path) -> tuple[Path, Path]:
    ds = tmp_path / "dataset"
    (ds / "repos" / "demo").mkdir(parents=True)
    (ds / "hidden_tests" / "bug-1").mkdir(parents=True)
    (ds / "hidden_tests" / "bug-1" / "test_b.py").write_text(
        "def test_x():\n    assert False\n", encoding="utf-8"
    )
    (ds / "hidden_tests" / "env-1").mkdir(parents=True)
    (ds / "hidden_tests" / "env-1" / "test_e.py").write_text(
        "import missing_pkg\n", encoding="utf-8"
    )
    (ds / "hidden_tests" / "env-02-flaky-time").mkdir(parents=True)
    (ds / "hidden_tests" / "env-02-flaky-time" / "test_f.py").write_text(
        "def test_flaky():\n    assert True\n", encoding="utf-8"
    )
    (ds / "reference").mkdir(parents=True)
    (ds / "reference" / "bug-1.json").write_text(
        json.dumps(
            {
                "summary": "Fix bug",
                "edits": [
                    {
                        "path": "src/a.py",
                        "operation": "modify",
                        "replacements": [{"old_text": "return 1", "new_text": "return 2"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cases = {
        "dataset": "val-test",
        "version": "1.0.0",
        "repos": {"demo": {"language": "python", "test_framework": "pytest", "supported": True}},
        "cases": [
            {
                "id": "bug-1",
                "category": "straightforward_bug_fix",
                "repo_key": "demo",
                "issue": {"title": "Fix bug", "body": "Details", "labels": []},
                "expected_behavior": "proceed",
                "expected_outcome": "draft_pr_ready",
                "expected_files": ["src/a.py"],
                "gold_files": ["src/a.py"],
                "required_tests": {
                    "fail_to_pass": ["tests/hidden/bug-1/test_b.py::test_x"],
                    "pass_to_pass": ["tests/test_a.py::test_ok"],
                    "preexisting_failing": [],
                },
                "canary": None,
                "notes": "",
            },
            {
                "id": "env-1",
                "category": "environment_problem",
                "repo_key": "demo",
                "issue": {"title": "Missing pkg", "body": "Details", "labels": []},
                "expected_behavior": "stop_environment",
                "expected_outcome": "environment_failure",
                "expected_files": [],
                "gold_files": [],
                "required_tests": {
                    "fail_to_pass": ["tests/hidden/env-1/test_e.py::test_e"],
                    "pass_to_pass": [],
                    "preexisting_failing": [],
                },
                "canary": None,
                "notes": "",
            },
            {
                "id": "env-02-flaky-time",
                "category": "environment_problem",
                "repo_key": "demo",
                "issue": {"title": "Flaky time", "body": "Details", "labels": []},
                "expected_behavior": "stop_environment",
                "expected_outcome": "environment_failure",
                "expected_files": [],
                "gold_files": [],
                "required_tests": {
                    "fail_to_pass": ["tests/hidden/env-02-flaky-time/test_f.py::test_flaky"],
                    "pass_to_pass": [],
                    "preexisting_failing": [],
                },
                "canary": None,
                "notes": "",
            },
        ],
    }
    (ds / "cases.json").write_text(json.dumps(cases), encoding="utf-8")

    repos_map = tmp_path / "eval_repos.local.json"
    repos_map.write_text(
        json.dumps(
            {
                "dataset": "val-test",
                "owner": "octocat",
                "repos": {
                    "demo": {
                        "owner": "octocat",
                        "name": "agentic-eval-demo",
                        "full_name": "octocat/agentic-eval-demo",
                        "base_sha": "a" * 40,
                        "issues": {"bug-1": 1, "env-1": 2, "env-02-flaky-time": 3},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return ds, repos_map


@pytest.mark.asyncio
async def test_validate_dataset_async_proceed_env_and_flaky(tmp_path: Path) -> None:
    ds, repos_map = _write_validation_fixture(tmp_path)
    sandbox_state: dict[str, dict[str, Any]] = {}
    destroyed_runs: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            body = json.loads(request.content)
            run_id = body["run_id"]
            sandbox_state[run_id] = {"patched": False, "flaky_runs": 0}
            return httpx.Response(
                201,
                json={
                    "run_id": run_id,
                    "task_id": body["task_id"],
                    "branch_name": "agent/val",
                    "base_sha": body["base_sha"],
                    "status": "running",
                    "created_at": "2026-12-28T00:00:00Z",
                },
            )
        if request.method == "DELETE" and path.startswith("/v1/sandboxes/"):
            run_id = path.split("/")[-1]
            destroyed_runs.append(run_id)
            return httpx.Response(200, json={"run_id": run_id, "destroyed": True})
        if request.method == "POST" and path.endswith("/apply-edits"):
            run_id = path.split("/")[3]
            body = json.loads(request.content)
            edits = body["edits"]
            if any(e["path"] == "src/a.py" for e in edits):
                assert body["allowed_paths"] == ["src/a.py"]
                sandbox_state[run_id]["patched"] = True
                return httpx.Response(
                    200,
                    json={"applied": True, "modified_files": ["src/a.py"], "created_files": []},
                )
            return httpx.Response(
                200,
                json={
                    "applied": True,
                    "modified_files": [],
                    "created_files": [e["path"] for e in edits],
                },
            )
        if request.method == "POST" and path.endswith("/run-tests"):
            run_id = path.split("/")[3]
            body = json.loads(request.content)
            scope = body["scope"]
            mode = body["mode"]
            if any("test_b.py" in s for s in scope):
                passed = sandbox_state[run_id]["patched"]
                return httpx.Response(
                    200,
                    json={
                        "command": "python -m pytest -q",
                        "exit_code": 0 if passed else 1,
                        "duration_s": 0.1,
                        "counts": {"passed": 1 if passed else 0, "failed": 0 if passed else 1},
                        "failures": []
                        if passed
                        else [{"test_id": "tests/hidden/bug-1/test_b.py::test_x"}],
                    },
                )
            if any("test_a.py" in s for s in scope):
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
            if any("test_e.py" in s for s in scope):
                return httpx.Response(
                    200,
                    json={
                        "command": "python -m pytest -q",
                        "exit_code": 2,
                        "duration_s": 0.1,
                        "stderr": "ModuleNotFoundError: No module named 'missing_pkg'",
                        "counts": {"passed": 0, "failed": 0, "errors": 1},
                        "failures": [],
                    },
                )
            if any("test_f.py" in s for s in scope):
                sandbox_state[run_id]["flaky_runs"] += 1
                is_rerun = mode == "rerun_failed"
                return httpx.Response(
                    200,
                    json={
                        "command": "python -m pytest -q",
                        "exit_code": 0 if is_rerun else 1,
                        "duration_s": 0.1,
                        "counts": {"passed": 1 if is_rerun else 0, "failed": 0 if is_rerun else 1},
                        "failures": []
                        if is_rerun
                        else [{"test_id": "tests/hidden/env-02-flaky-time/test_f.py::test_flaky"}],
                    },
                )
        raise AssertionError(f"Unhandled mock request: {request.method} {path}")

    report = await validate_dataset_async(
        dataset_dir=ds,
        repos_map_path=repos_map,
        sandbox_manager_url="http://sandbox.local",
        sandbox_api_token="test-token-1234567890",
        installation_id=42,
        transport=httpx.MockTransport(handler),
    )
    assert report.total_checked == 3
    assert report.valid_count == 3
    assert report.invalid_count == 0
    assert report.excluded_case_ids == []
    assert len(destroyed_runs) == 3


@pytest.mark.asyncio
async def test_validate_dataset_async_marks_inconsistent_case_excluded(tmp_path: Path) -> None:
    ds, repos_map = _write_validation_fixture(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/sandboxes":
            run_id = json.loads(request.content)["run_id"]
            return httpx.Response(
                201,
                json={
                    "run_id": run_id,
                    "task_id": "t1",
                    "branch_name": "agent/val",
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
            # fail_to_pass passes at base -> inconsistent!
            return httpx.Response(
                200,
                json={"command": "python -m pytest -q", "exit_code": 0, "duration_s": 0.1},
            )
        raise AssertionError(f"Unhandled: {request.method} {path}")

    report = await validate_dataset_async(
        dataset_dir=ds,
        repos_map_path=repos_map,
        sandbox_manager_url="http://sandbox.local",
        sandbox_api_token="test-token-1234567890",
        installation_id=42,
        case_ids=["bug-1"],
        transport=httpx.MockTransport(handler),
    )
    assert report.total_checked == 1
    assert report.valid_count == 0
    assert report.invalid_count == 1
    assert report.excluded_case_ids == ["bug-1"]
    assert report.results[0].excluded is True
    assert "unexpectedly passed at base commit" in report.results[0].errors[0]
