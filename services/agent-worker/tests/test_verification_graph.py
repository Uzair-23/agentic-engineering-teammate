from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import TaskStatus
from shared_schemas import (
    FileEdit,
    GeneratedEditsBatch,
    TextReplacement,
)
from shared_schemas.review import (
    ReviewReport,
    ReviewRisk,
    TestCoverageAssessment,
    VerificationResult,
)

from graphs.investigation import resume_plan_approval_pipeline
from tests.test_coding_graph import (
    _approve_latest_plan,
    _build_sandbox_client,
    _DummyGH,
    _make_fake_checkout,
    _run_up_to_approval,
    _valid_edits_batch,
)
from tests.test_testing_graph import _ok_test_payload, _TestingMockSandboxServer
from worker.runner import run_resume_async


def _review_payload(
    *,
    matches_plan: bool = True,
    cited_tests: list[str] | None = None,
    high_risk_file: str | None = None,
    high_risk_line_range: str | None = None,
) -> ReviewReport:
    risks = []
    if high_risk_file is not None:
        risks.append(
            ReviewRisk(
                description="Potential bug",
                severity="high",
                file=high_risk_file,
                line_range=high_risk_line_range,
            )
        )
    return ReviewReport(
        matches_plan=matches_plan,
        correctness_risks=risks,
        test_coverage=TestCoverageAssessment(
            covers_reported_behavior="yes",
            cited_tests=cited_tests if cited_tests is not None else ["tests/test_slicing.py"],
            reasoning="Tests cover slice_items",
        ),
        summary="Clean fix",
    )


def _repair_edit_batch(
    *, path: str = "app/calc.py", new_text: str = "return a - b"
) -> GeneratedEditsBatch:
    return GeneratedEditsBatch(
        edits=[
            FileEdit(
                path=path,
                operation="modify",
                replacements=[
                    TextReplacement(
                        old_text="def subtract(a: int, b: int) -> int:",
                        new_text=(
                            f"def subtract(a: int, b: int) -> int:\n    # {new_text.strip()}"
                        ),
                    )
                ],
            )
        ],
        summary="Repair failing subtract",
    )


def _fail_payload(
    test_id: str = "tests/test_calc.py::test_sub",
    *,
    msg: str = "AssertionError: bad",
    frames: list[str] | None = None,
    count: int = 1,
) -> dict[str, Any]:
    failures = [
        {
            "test_id": f"{test_id}_{i}" if i > 0 else test_id,
            "file": "tests/test_calc.py",
            "line": 10,
            "message": msg,
            "excerpt": "assert False",
            "repo_frames": frames if frames is not None else ["app/calc.py:2"],
        }
        for i in range(count)
    ]
    return _ok_test_payload(passed=0, failed=count, exit_code=1, failures=failures)


@pytest.mark.asyncio
async def test_verification_pass_first_time_ready_for_review(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _review_payload()],
    )
    approval = _approve_latest_plan(task, db)
    server = _TestingMockSandboxServer(run_tests_handler=lambda _b: _ok_test_payload(passed=4))
    sc = _build_sandbox_client(db, run, server)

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
        sandbox_client=sc,
    )
    await sc.aclose()

    assert stage == "ready_for_review"
    assert task.status == TaskStatus.AWAITING_HUMAN_REVIEW
    assert not server.active_sandboxes
    ver_arts = [a for a in db.artifacts.values() if a.artifact_type == "verification_result"]
    assert len(ver_arts) == 1
    vr = VerificationResult.model_validate(ver_arts[0].artifact_metadata)
    assert vr.outcome == "ready_for_review"
    assert vr.reasons == []


@pytest.mark.asyncio
async def test_verification_pass_after_one_repair(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _repair_edit_batch(), _review_payload()],
    )
    approval = _approve_latest_plan(task, db)
    state_box = {"repaired": False}

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["baseline"]:
            return _ok_test_payload(passed=2)
        if body["mode"] == "rerun_failed" and not state_box["repaired"]:
            return _fail_payload()
        if body["mode"] == "relevant" and not state_box["repaired"]:
            return _fail_payload()
        return _ok_test_payload(passed=3)

    class _RepairAwareServer(_TestingMockSandboxServer):
        def build_transport(self) -> Any:
            t = super().build_transport()
            orig = t.handler

            async def _h(req: Any) -> Any:
                if req.url.path.endswith("/apply-edits") and len(self.apply_calls) >= 1:
                    state_box["repaired"] = True
                r = orig(req)
                return r if isinstance(r, httpx.Response) else await r

            return httpx.MockTransport(_h)

    server = _RepairAwareServer(run_tests_handler=_handler)
    sc = _build_sandbox_client(db, run, server)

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
        sandbox_client=sc,
    )
    await sc.aclose()

    assert stage == "ready_for_review"
    ev_types = [e.event_type for e in db.events]
    assert "repair_attempt_started" in ev_types
    assert "repair_attempt_finished" in ev_types
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_verification_fails_after_two_repairs(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[
            _valid_edits_batch(),
            _repair_edit_batch(new_text="try1"),
            _repair_edit_batch(new_text="try2"),
        ],
    )
    approval = _approve_latest_plan(task, db)
    calls = {"n": 0}

    def _handler(body: dict[str, Any]) -> dict[str, Any]:
        if body["baseline"]:
            return _ok_test_payload(passed=2)
        calls["n"] += 1
        # Different message each time so no_progress doesn't trigger before attempt 2
        return _fail_payload(msg=f"AssertionError attempt {calls['n']}")

    server = _TestingMockSandboxServer(run_tests_handler=_handler)
    sc = _build_sandbox_client(db, run, server)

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
        sandbox_client=sc,
    )
    await sc.aclose()

    assert stage == "needs_human_review"
    vr = VerificationResult.model_validate(
        [a for a in db.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert "REPAIR_LIMIT_EXCEEDED" in vr.reasons
    assert len(vr.repair_attempts) == 2
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_verification_out_of_scope_repair_never_applies(tmp_path: Path) -> None:
    out_of_scope_batch = GeneratedEditsBatch(
        edits=[
            FileEdit(
                path="app/unapproved.py",
                operation="create",
                content="x = 1\n",
            )
        ],
        summary="Out of scope",
    )
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), out_of_scope_batch],
    )
    approval = _approve_latest_plan(task, db)
    server = _TestingMockSandboxServer(
        run_tests_handler=lambda body: (
            _ok_test_payload(passed=2) if body["baseline"] else _fail_payload()
        )
    )
    sc = _build_sandbox_client(db, run, server)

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
        sandbox_client=sc,
    )
    await sc.aclose()

    assert stage == "needs_human_review"
    # Only the initial coding apply_edits happened; repair out-of-scope was never applied!
    assert len(server.apply_calls) == 1
    vr = VerificationResult.model_validate(
        [a for a in db.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert "REPAIR_OUT_OF_SCOPE" in vr.reasons
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_verification_no_progress_and_regression_worse(tmp_path: Path) -> None:
    # 1. No progress: identical failure message before and after attempt 1
    t1, r1, db1, red1, sav1, rot1, _p1, set1 = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _repair_edit_batch()],
    )
    app1 = _approve_latest_plan(t1, db1)
    srv1 = _TestingMockSandboxServer(
        run_tests_handler=lambda b: (
            _ok_test_payload(passed=2) if b["baseline"] else _fail_payload(msg="same exact error")
        )
    )
    sc1 = _build_sandbox_client(db1, r1, srv1)
    st1 = await run_resume_async(
        str(r1.id),
        str(app1.id),
        settings=set1,
        session_factory=db1.session_factory(),
        redis_client=red1,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=rot1,
        checkpointer=sav1,
        sandbox_client=sc1,
    )
    await sc1.aclose()
    assert st1 == "needs_human_review"
    vr1 = VerificationResult.model_validate(
        [a for a in db1.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert "REPAIR_NO_PROGRESS" in vr1.reasons

    # 2. Regression worse: 1 failure -> 2 failures after repair
    t2, r2, db2, red2, sav2, rot2, _p2, set2 = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _repair_edit_batch()],
    )
    app2 = _approve_latest_plan(t2, db2)
    phase_cnt = {"after_repair": False}

    def _worse_handler(b: dict[str, Any]) -> dict[str, Any]:
        if b["baseline"]:
            return _ok_test_payload(passed=2)
        if len(srv2.apply_calls) > 1:
            phase_cnt["after_repair"] = True
        return _fail_payload(count=2 if phase_cnt["after_repair"] else 1)

    srv2 = _TestingMockSandboxServer(run_tests_handler=_worse_handler)
    sc2 = _build_sandbox_client(db2, r2, srv2)
    st2 = await run_resume_async(
        str(r2.id),
        str(app2.id),
        settings=set2,
        session_factory=db2.session_factory(),
        redis_client=red2,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=rot2,
        checkpointer=sav2,
        sandbox_client=sc2,
    )
    await sc2.aclose()
    assert st2 == "needs_human_review"
    vr2 = VerificationResult.model_validate(
        [a for a in db2.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert "REPAIR_REGRESSION_WORSE" in vr2.reasons


@pytest.mark.asyncio
async def test_verification_review_dropped_citations_and_incomplete(tmp_path: Path) -> None:
    bad_review = _review_payload(
        cited_tests=["tests/nonexistent.py::test_x"],
        high_risk_file="app/not_in_diff.py",
        high_risk_line_range="999",
    )
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), bad_review],
    )
    # Force diff trimming by shrinking LLM_MAX_REQUEST_TOKENS (keeping > max_completion_tokens)
    settings = settings.model_copy(
        update={
            "LLM_MAX_REQUEST_TOKENS": 2500,
            "LLM_PRIMARY_MAX_COMPLETION_TOKENS": 1000,
        }
    )
    approval = _approve_latest_plan(task, db)

    class _HugeDiffServer(_TestingMockSandboxServer):
        def build_transport(self) -> Any:
            t = super().build_transport()
            orig = t.handler

            diff_calls = {"n": 0}

            async def _h(req: Any) -> Any:
                raw_r = orig(req)
                resp = raw_r if isinstance(raw_r, httpx.Response) else await raw_r
                if req.url.path.endswith("/diff"):
                    diff_calls["n"] += 1
                    if diff_calls["n"] >= 2:
                        data = json.loads(resp.content.decode("utf-8"))
                        data["diff_text"] = data["diff_text"] + ("\n+x = 1" * 500)
                        return httpx.Response(200, json=data)
                return resp

            return httpx.MockTransport(_h)

    server = _HugeDiffServer(run_tests_handler=lambda _b: _ok_test_payload(passed=2))
    sc = _build_sandbox_client(db, run, server)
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
        sandbox_client=sc,
    )
    await sc.aclose()

    assert stage == "needs_human_review"
    vr = VerificationResult.model_validate(
        [a for a in db.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert vr.review_report is not None
    assert vr.review_report.review_incomplete is True
    assert vr.review_report.correctness_risks[0].verified is False
    assert vr.review_report.test_coverage.covers_reported_behavior == "unclear"
    assert "REVIEW_INCOMPLETE" in vr.reasons


@pytest.mark.asyncio
async def test_verification_cancellation_mid_loop_destroys_sandbox(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch()],
    )
    approval = _approve_latest_plan(task, db)
    server = _TestingMockSandboxServer(
        run_tests_handler=lambda b: _ok_test_payload(passed=2) if b["baseline"] else _fail_payload()
    )
    sc = _build_sandbox_client(db, run, server)

    async def _cancel_at_repair(node_name: str) -> None:
        if node_name == "repair":
            await redis.set(f"task:cancel:{task.id}", "1")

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
        sandbox_client=sc,
        on_before_node=_cancel_at_repair,
    )
    await sc.aclose()

    assert stage == "cancelled"
    assert task.status == TaskStatus.CANCELLED
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_verification_resume_from_checkpoint_uses_ensure_sandbox(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _review_payload()],
    )
    approval = _approve_latest_plan(task, db)
    server = _TestingMockSandboxServer(run_tests_handler=lambda _b: _ok_test_payload(passed=2))
    sc = _build_sandbox_client(db, run, server)

    from worker.runner import WorkerExecutionContext

    ctx = WorkerExecutionContext(
        settings=settings,
        task_id=task.id,
        run_id=run.id,
        repository=db.repository,
        installation=db.installation,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        audit=sc._audit,  # type: ignore[arg-type]
        router=router,
        check_cancelled=lambda _s: __import__("asyncio").sleep(0),
        ensure_checkout=_make_fake_checkout(tmp_path),
        sandbox_client=sc,
    )

    async def _crash_at_review(node_name: str) -> None:
        if node_name == "review":
            # Simulate sandbox disappearing before resume (resetting workspace to base_sha)
            server.active_sandboxes.clear()
            server.files = dict(server.initial_files)
            raise RuntimeError("Simulated crash before review")

    with pytest.raises(RuntimeError, match="Simulated crash"):
        await resume_plan_approval_pipeline(
            ctx,
            approval_id=approval.id,
            checkpointer=saver,
            on_before_node=_crash_at_review,
        )

    assert len(server.create_calls) == 1
    resumed = await resume_plan_approval_pipeline(
        ctx,
        approval_id=approval.id,
        checkpointer=saver,
    )
    await sc.aclose()

    assert resumed.current_stage == "ready_for_review"
    # ensure_sandbox rematerialized the sandbox once
    assert len(server.create_calls) == 2
    assert any(e.event_type == "sandbox_rematerialized" for e in db.events)
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_verification_budget_exhaustion_stops_cleanly(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch()],
    )
    approval = _approve_latest_plan(task, db)
    server = _TestingMockSandboxServer(
        run_tests_handler=lambda b: _ok_test_payload(passed=2) if b["baseline"] else _fail_payload()
    )
    sc = _build_sandbox_client(db, run, server)

    # Exhaust task budget right before repair_decision
    async def _drain_budget(node_name: str) -> None:
        if node_name == "repair_decision":
            from llm.base import LLMUsage

            router.budget.record_usage(
                str(task.id),
                LLMUsage(input_tokens=59800, output_tokens=0, total_tokens=59800),
                node="repair",
            )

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
        sandbox_client=sc,
        on_before_node=_drain_budget,
    )
    await sc.aclose()

    assert stage == "needs_human_review"
    vr = VerificationResult.model_validate(
        [a for a in db.artifacts.values() if a.artifact_type == "verification_result"][
            0
        ].artifact_metadata
    )
    assert "BUDGET_EXHAUSTED" in vr.reasons
    assert not server.active_sandboxes
