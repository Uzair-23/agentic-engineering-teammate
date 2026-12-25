from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import TaskStatus
from shared_schemas import (
    ImplementationPlan,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
)
from shared_schemas.testing import TestRunResult

from policies.test_selection import detect_test_setup, select_tests
from tests.test_coding_graph import (
    _approve_latest_plan,
    _build_sandbox_client,
    _DummyGH,
    _make_fake_checkout,
    _MockSandboxServer,
    _run_up_to_approval,
    _valid_edits_batch,
)
from worker.runner import run_resume_async


class _TestingMockSandboxServer(_MockSandboxServer):
    """Extends Phase 5 _MockSandboxServer with /run-tests scripted responses."""

    def __init__(
        self,
        *,
        run_tests_handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        super().__init__()
        self._run_tests_handler = run_tests_handler
        self.run_tests_calls: list[dict[str, Any]] = []

    def build_transport(self) -> httpx.MockTransport:
        base_transport = super().build_transport()
        base_handler = base_transport.handler

        async def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/run-tests") and request.method == "POST":
                body = json.loads(request.content.decode("utf-8"))
                self.run_tests_calls.append(body)
                payload = self._run_tests_handler(body)
                return httpx.Response(200, json=payload)
            resp = base_handler(request)
            if isinstance(resp, httpx.Response):
                return resp
            return await resp

        return httpx.MockTransport(_handler)


def _ok_test_payload(
    *,
    passed: int = 2,
    failed: int = 0,
    errors: int = 0,
    skipped: int = 0,
    exit_code: int = 0,
    stdout: str = "",
    failures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "command": "python -m pytest -q -p no:cacheprovider --junitxml=/tmp/pytest-junit.xml",
        "argv": ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        "exit_code": exit_code,
        "duration_s": 0.15,
        "oom_killed": False,
        "timed_out": False,
        "sandbox_destroyed": False,
        "output_truncated": False,
        "stdout": stdout,
        "stderr": "",
        "resource_usage": {},
        "counts": {
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped": skipped,
        },
        "failures": failures or [],
        "truncated_failures_count": 0,
        "xml_parsed": True,
    }


def test_detect_test_setup_and_select_tests_deterministic(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("def test_add(): pass\n", encoding="utf-8")

    setup = detect_test_setup(
        {"test_frameworks": ["pytest"]},
        ["pyproject.toml", "pkg/calc.py", "tests/test_calc.py"],
        dependency_install_enabled=False,
    )
    assert setup.framework == "pytest"
    assert setup.test_directories == ["tests"]
    assert setup.third_party_deps_needed is True

    plan = ImplementationPlan(
        objective="Fix add",
        summary="Fix add in pkg/calc.py",
        steps=[PlanStep(id="s1", type="modify", description="Fix calc", files=["pkg/calc.py"])],
        files_to_change=[PlanFileChange(path="pkg/calc.py", change="modify", reason="fix")],
        tests=[PlanTest(path="tests/test_calc.py", action="update", description="test add")],
        test_commands=["pytest -q tests/test_extra.py::test_one"],
        risks=[PlanRisk(description="low", mitigation="keep tests")],
        assumptions=["pytest is installed"],
    )
    selected = select_tests(
        plan,
        ["pkg/calc.py"],
        repo_path=str(tmp_path),
        broad_max_tests=500,
    )
    assert "tests/test_calc.py" in selected.relevant_targets
    assert "tests/test_extra.py::test_one" in selected.relevant_targets


@pytest.mark.asyncio
async def test_stage_a_happy_path_runs_relevant_and_broad_suite(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["mode"] == "broad":
            return _ok_test_payload(passed=10)
        return _ok_test_payload(passed=3)

    server = _TestingMockSandboxServer(run_tests_handler=_handler)
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_tests=True,
    )
    await sandbox_client.aclose()

    assert stage == "aggregate_tests"
    modes = [(c["mode"], c["baseline"]) for c in server.run_tests_calls]
    assert modes == [("relevant", True), ("relevant", False), ("broad", False)]
    test_run_arts = [a for a in db.artifacts.values() if a.artifact_type == "test_run"]
    assert len(test_run_arts) >= 4
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_stage_a_skips_broad_when_collected_exceeds_limit(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    settings = settings.model_copy(update={"TEST_BROAD_MAX_TESTS": 5})
    approval = _approve_latest_plan(task, db)

    server = _TestingMockSandboxServer(run_tests_handler=lambda _b: _ok_test_payload(passed=5))
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_tests=True,
    )
    await sandbox_client.aclose()

    assert stage == "aggregate_tests"
    assert all(c["mode"] != "broad" for c in server.run_tests_calls)
    assert any(e.event_type == "broad_tests_skipped" for e in db.events)


@pytest.mark.asyncio
async def test_stage_a_flaky_rerun_marks_flaky_and_runs_broad(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["baseline"]:
            return _ok_test_payload(passed=2)
        if body["mode"] == "relevant":
            return _ok_test_payload(
                passed=1,
                failed=1,
                exit_code=1,
                failures=[
                    {
                        "test_id": "tests/test_slicing.py::test_timing",
                        "file": "tests/test_slicing.py",
                        "line": 10,
                        "message": "AssertionError",
                        "excerpt": "flaky",
                        "repo_frames": ["tests/test_slicing.py:10"],
                    }
                ],
            )
        if body["mode"] == "rerun_failed":
            return _ok_test_payload(passed=1)
        return _ok_test_payload(passed=8)

    server = _TestingMockSandboxServer(run_tests_handler=_handler)
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_tests=True,
    )
    await sandbox_client.aclose()

    assert stage == "aggregate_tests"
    assert [c["mode"] for c in server.run_tests_calls] == [
        "relevant",
        "relevant",
        "rerun_failed",
        "broad",
    ]
    agg_ev = [e for e in db.events if e.event_type == "tests_aggregated"][-1]
    assert agg_ev.payload["relevant_classification"] == "passed"
    assert agg_ev.payload["failure_labels"] == [
        {"test_id": "tests/test_slicing.py::test_timing", "label": "flaky"}
    ]


@pytest.mark.asyncio
async def test_stage_a_pre_existing_failure_labeled_correctly(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)

    failing_case = [
        {
            "test_id": "tests/test_slicing.py::test_old_bug",
            "file": "tests/test_slicing.py",
            "line": 5,
            "message": "AssertionError",
            "excerpt": "old bug",
            "repo_frames": ["tests/test_slicing.py:5"],
        }
    ]

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["mode"] in {"relevant", "rerun_failed"}:
            return _ok_test_payload(passed=1, failed=1, exit_code=1, failures=failing_case)
        return _ok_test_payload(passed=5)

    server = _TestingMockSandboxServer(run_tests_handler=_handler)
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_tests=True,
    )
    await sandbox_client.aclose()

    assert stage == "aggregate_tests"
    agg_ev = [e for e in db.events if e.event_type == "tests_aggregated"][-1]
    assert agg_ev.payload["failure_labels"] == [
        {"test_id": "tests/test_slicing.py::test_old_bug", "label": "pre_existing"}
    ]


@pytest.mark.asyncio
async def test_stage_a_env_failure_flag_off_routes_to_human_review(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["baseline"]:
            return _ok_test_payload(
                exit_code=2,
                stdout="ModuleNotFoundError: No module named 'httpx'",
            )
        return _ok_test_payload(
            exit_code=2,
            stdout=(
                "ERROR collecting tests/test_slicing.py\n"
                "ModuleNotFoundError: No module named 'httpx'"
            ),
        )

    server = _TestingMockSandboxServer(run_tests_handler=_handler)
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_tests=True,
    )
    await sandbox_client.aclose()

    assert stage == "needs_human_review"
    assert task.status == TaskStatus.AWAITING_HUMAN_REVIEW
    assert task.current_stage == "needs_human_review"
    assert not server.active_sandboxes
    agg_arts = [
        a
        for a in db.artifacts.values()
        if a.artifact_type == "test_run" and "relevant" in a.artifact_metadata
    ]
    assert len(agg_arts) == 1
    rel = TestRunResult.model_validate(agg_arts[0].artifact_metadata["relevant"])
    assert rel.classification == "environment_failure"
    assert rel.environment_failure_kind == "dependencies_not_installed"
