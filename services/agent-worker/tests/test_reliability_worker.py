from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from app.models import (
    AgentEvent,
    Approval,
    DeadLetter,
    Task,
    TaskRun,
    TaskStatus,
)
from pydantic import SecretStr
from shared_schemas import FailureReason

from core.config import WorkerSettings
from llm.base import LLMRequest, LLMResponse, LLMUsage
from llm.errors import LLMProviderError, PermanentProviderError, TransientProviderError
from llm.rate_limit import InMemoryDailyQuotaStore
from llm.router import LLMRouter
from worker.runner import (
    _execute_with_heartbeat_and_timeout,
    record_dead_letter_async,
    sweep_stuck_runs_async,
)
from worker.tasks import _run_with_bounded_retries


def _make_worker_settings(**overrides: Any) -> WorkerSettings:
    defaults: dict[str, Any] = {
        "GROQ_API_KEY": SecretStr("gsk_test_key"),
        "LLM_PRIMARY_PROVIDER": "groq",
        "LLM_PRIMARY_MODEL": "openai/gpt-oss-120b",
        "LLM_PRIMARY_RPM": 30,
        "LLM_PRIMARY_RPD": 1000,
        "LLM_PRIMARY_TPM": 8000,
        "LLM_PRIMARY_TPD": 200000,
        "LLM_FALLBACK_PROVIDER": "groq",
        "LLM_FALLBACK_MODEL": "openai/gpt-oss-20b",
        "LLM_FALLBACK_ENABLED": False,
        "LLM_FALLBACK_RPM": 30,
        "LLM_FALLBACK_RPD": 1000,
        "LLM_FALLBACK_TPM": 8000,
        "LLM_FALLBACK_TPD": 200000,
        "TASK_TOKEN_BUDGET": 30000,
        "LLM_REQUEST_TIMEOUT_SECONDS": 5.0,
        "LLM_MAX_TRANSIENT_RETRIES": 1,
        "RUN_HEARTBEAT_INTERVAL_SECONDS": 0.02,
        "TASK_MAX_DURATION_SECONDS": 5.0,
        "CELERY_TASK_MAX_RETRIES": 2,
        "STUCK_THRESHOLD_ANALYZING_SECONDS": 60,
        "STUCK_THRESHOLD_CODING_SECONDS": 60,
    }
    defaults.update(overrides)
    return WorkerSettings(**defaults)


class _MemResult:
    def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
        self._value = value
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value

    def all(self) -> list[Any]:
        return list(self._rows)


class _MemStore:
    def __init__(self) -> None:
        self.tasks: dict[uuid.UUID, Task] = {}
        self.runs: dict[uuid.UUID, TaskRun] = {}
        self.approvals: dict[uuid.UUID, Approval] = {}
        self.events: list[AgentEvent] = []
        self.dead_letters: list[DeadLetter] = []
        self.heartbeat_history: list[datetime] = []


class _MemSession:
    def __init__(self, store: _MemStore) -> None:
        self.store = store
        self.bind = None

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if isinstance(obj, AgentEvent):
            self.store.events.append(obj)
        elif isinstance(obj, DeadLetter):
            self.store.dead_letters.append(obj)

    async def commit(self) -> None:
        for run in self.store.runs.values():
            if run.heartbeat_at is not None and (
                not self.store.heartbeat_history
                or self.store.heartbeat_history[-1] != run.heartbeat_at
            ):
                self.store.heartbeat_history.append(run.heartbeat_at)

    async def execute(self, stmt: Any) -> _MemResult:
        sql_text = str(stmt)
        if "FROM task_runs JOIN tasks" in sql_text:
            running_statuses = {
                TaskStatus.QUEUED,
                TaskStatus.ANALYZING,
                TaskStatus.CODING,
                TaskStatus.TESTING,
                TaskStatus.REVIEWING,
                TaskStatus.CREATING_PR,
            }
            rows = []
            for run in self.store.runs.values():
                task = self.store.tasks.get(run.task_id)
                if (
                    task is not None
                    and run.status in running_statuses
                    and task.status in running_statuses
                ):
                    rows.append((run, task))
            return _MemResult(rows=rows)
        if "max(agent_events.created_at)" in sql_text:
            run_id = next(iter(stmt.compile().params.values()))
            dates = [e.created_at for e in self.store.events if e.run_id == run_id]
            return _MemResult(value=max(dates) if dates else None)
        if "FROM approvals" in sql_text:
            run_id = next(iter(stmt.compile().params.values()))
            approved = [
                a.id
                for a in self.store.approvals.values()
                if a.run_id == run_id and a.decision == "approved"
            ]
            return _MemResult(value=approved[-1] if approved else None)
        if "FROM task_runs" in sql_text:
            run_id = next(iter(stmt.compile().params.values()))
            return _MemResult(value=self.store.runs.get(run_id))
        if "FROM tasks" in sql_text:
            task_id = next(iter(stmt.compile().params.values()))
            return _MemResult(value=self.store.tasks.get(task_id))
        return _MemResult(value=None)


def _session_factory_for(store: _MemStore) -> Any:
    @asynccontextmanager
    async def _factory() -> AsyncIterator[_MemSession]:
        yield _MemSession(store)

    return _factory


def _seed_run(
    store: _MemStore,
    *,
    status: TaskStatus = TaskStatus.ANALYZING,
    heartbeat_at: datetime | None = None,
    stuck_recovery_count: int = 0,
    active_execution_seconds: float = 0.0,
) -> tuple[Task, TaskRun]:
    now = datetime.now(UTC)
    task = Task(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        issue_number=1,
        status=status,
        current_stage=status.value.lower(),
        created_by=uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()),
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(
        id=uuid.uuid4(),
        task_id=task.id,
        status=status,
        started_at=heartbeat_at or now,
        heartbeat_at=heartbeat_at,
        stuck_recovery_count=stuck_recovery_count,
        active_execution_seconds=active_execution_seconds,
        created_at=heartbeat_at or now,
        updated_at=heartbeat_at or now,
    )
    store.tasks[task.id] = task
    store.runs[run.id] = run
    return task, run


@pytest.mark.asyncio
async def test_heartbeat_updates_periodically_and_wall_clock_excludes_wait_time() -> None:
    store = _MemStore()
    _, run = _seed_run(store, active_execution_seconds=0.0)
    settings = _make_worker_settings(
        RUN_HEARTBEAT_INTERVAL_SECONDS=0.02,
        TASK_MAX_DURATION_SECONDS=0.15,
    )

    async def _segment() -> str:
        await asyncio.sleep(0.06)
        return "paused_for_human"

    res = await _execute_with_heartbeat_and_timeout(
        run.id,
        session_factory=_session_factory_for(store),
        settings=settings,
        stage_fn=lambda: "analyzing",
        coro_factory=_segment,
    )
    assert res == "paused_for_human"
    assert len(store.heartbeat_history) >= 2
    assert 0.05 <= run.active_execution_seconds < 0.15

    # Simulate waiting 2 hours for human approval (does not touch active_execution_seconds),
    # then resume with a segment that exceeds the remaining budget -> TaskWallClockTimeoutError.
    from worker.runner import TaskWallClockTimeoutError

    async def _too_slow() -> str:
        await asyncio.sleep(0.25)
        return "done"

    with pytest.raises(TaskWallClockTimeoutError):
        await _execute_with_heartbeat_and_timeout(
            run.id,
            session_factory=_session_factory_for(store),
            settings=settings,
            stage_fn=lambda: "coding",
            coro_factory=_too_slow,
        )


@pytest.mark.asyncio
async def test_watchdog_reenqueues_once_then_fails_run_stuck_and_ignores_awaiting() -> None:
    store = _MemStore()
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=120)
    task_ana, run_ana = _seed_run(store, status=TaskStatus.ANALYZING, heartbeat_at=stale)
    _, run_wait = _seed_run(store, status=TaskStatus.AWAITING_PLAN_APPROVAL, heartbeat_at=stale)
    task_code, run_code = _seed_run(
        store,
        status=TaskStatus.CODING,
        heartbeat_at=stale,
        stuck_recovery_count=1,
    )

    reenqueued_inv: list[tuple[str, str]] = []
    destroyed_sandboxes: list[str] = []

    class _FakeSandboxClient:
        async def destroy_sandbox(self, run_id: str) -> bool:
            destroyed_sandboxes.append(run_id)
            return True

        async def aclose(self) -> None:
            return None

    summary = await sweep_stuck_runs_async(
        settings=_make_worker_settings(),
        session_factory=_session_factory_for(store),
        enqueue_investigation_fn=lambda tid, rid: reenqueued_inv.append((tid, rid)),
        enqueue_resume_fn=lambda *_args: None,
        sandbox_client=_FakeSandboxClient(),  # type: ignore[arg-type]
        now_fn=lambda: now,
    )

    assert summary == {"reenqueued": 1, "failed": 1}
    assert reenqueued_inv == [(str(task_ana.id), str(run_ana.id))]
    assert run_ana.stuck_recovery_count == 1
    assert run_wait.status == TaskStatus.AWAITING_PLAN_APPROVAL
    assert task_code.status == TaskStatus.FAILED
    assert task_code.failure_reason == FailureReason.RUN_STUCK.value
    assert destroyed_sandboxes == [str(run_code.id)]


def test_bounded_celery_retries_then_dead_letters(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _MemStore()
    task, run = _seed_run(store, status=TaskStatus.ANALYZING)
    settings = _make_worker_settings(CELERY_TASK_MAX_RETRIES=2)
    monkeypatch.setattr("worker.tasks.load_worker_settings", lambda: settings)

    fake_celery = MagicMock()
    fake_celery.request = MagicMock(retries=1, id="celery-id-1")

    class _RetryExc(Exception):
        pass

    fake_celery.retry.side_effect = _RetryExc("retrying")

    async def _boom() -> str:
        raise RuntimeError("broker glitch")

    with pytest.raises(_RetryExc):
        _run_with_bounded_retries(
            fake_celery,
            task_name="agent_worker.run_investigation",
            coro_fn=_boom,
            task_id=str(task.id),
            run_id=str(run.id),
        )
    fake_celery.retry.assert_called_once()

    # Now exhaust retries (retries == max_retries == 2)
    fake_celery.request.retries = 2

    async def _record_via_mem(**kwargs: Any) -> uuid.UUID:
        return await record_dead_letter_async(
            session_factory=_session_factory_for(store),
            settings=settings,
            **kwargs,
        )

    monkeypatch.setattr("worker.tasks.record_dead_letter_async", _record_via_mem)
    with pytest.raises(RuntimeError, match="broker glitch"):
        _run_with_bounded_retries(
            fake_celery,
            task_name="agent_worker.run_investigation",
            coro_fn=_boom,
            task_id=str(task.id),
            run_id=str(run.id),
        )
    assert len(store.dead_letters) == 1
    assert store.dead_letters[0].attempts == 3
    assert task.status == TaskStatus.FAILED
    assert task.failure_reason == FailureReason.DEAD_LETTERED.value


@pytest.mark.asyncio
async def test_provider_permanent_error_no_retry_and_fallback_flag() -> None:
    calls: list[str] = []

    class _StubProvider:
        def __init__(self, name: str, model: str, exc: Exception | None = None) -> None:
            self.provider_name = name
            self.model = model
            self._exc = exc

        async def generate(self, request: LLMRequest) -> LLMResponse:
            _ = request
            calls.append(self.model)
            if self._exc is not None:
                raise self._exc
            return LLMResponse(
                text='{"ok": true}',
                provider=self.provider_name,
                model=self.model,
                latency_ms=1.0,
                usage=LLMUsage(input_tokens=10, output_tokens=5, total_tokens=15),
            )

    req = LLMRequest(
        task_id=str(uuid.uuid4()),
        run_id=str(uuid.uuid4()),
        node="investigate",
        system_message="sys",
        user_message="hi",
    )

    # Permanent error is never retried and never falls back when disabled
    router_no_fb = LLMRouter(
        settings=_make_worker_settings(LLM_FALLBACK_ENABLED=False),
        primary_provider=_StubProvider(
            "groq",
            "openai/gpt-oss-120b",
            PermanentProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "invalid api key",
                category="auth",
                status_code=401,
            ),
        ),
        fallback_provider=_StubProvider("groq", "openai/gpt-oss-20b"),
        daily_quota_store=InMemoryDailyQuotaStore(),
    )
    with pytest.raises(LLMProviderError):
        await router_no_fb.generate(req)
    assert calls == ["openai/gpt-oss-120b"]

    # Transient failure falls back when LLM_FALLBACK_ENABLED=True
    calls.clear()
    router_fb = LLMRouter(
        settings=_make_worker_settings(LLM_FALLBACK_ENABLED=True, LLM_MAX_TRANSIENT_RETRIES=0),
        primary_provider=_StubProvider(
            "groq",
            "openai/gpt-oss-120b",
            TransientProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "503 unavailable",
                status_code=503,
            ),
        ),
        fallback_provider=_StubProvider("groq", "openai/gpt-oss-20b"),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=lambda _s: asyncio.sleep(0),
    )
    resp = await router_fb.generate(req)
    assert resp.model == "openai/gpt-oss-20b"
    assert calls == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


def test_graph_checkpoint_preserves_completed_tool_results_on_resume() -> None:
    from typing import TypedDict

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command

    class _MiniState(TypedDict, total=False):
        tool_result: str
        plan: str

    tool_calls = 0
    model_calls = 0

    def _tool_node(_state: _MiniState) -> _MiniState:
        nonlocal tool_calls
        tool_calls += 1
        return {"tool_result": "read_file:ok"}

    def _model_node(state: _MiniState) -> _MiniState:
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            raise TransientProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "503",
                status_code=503,
            )
        return {"plan": f"built_from:{state['tool_result']}"}

    builder: Any = StateGraph(_MiniState)
    builder.add_node("tool_step", _tool_node)
    builder.add_node("model_step", _model_node)
    builder.add_edge(START, "tool_step")
    builder.add_edge("tool_step", "model_step")
    builder.add_edge("model_step", END)
    graph = builder.compile(checkpointer=MemorySaver())
    cfg: Any = {"configurable": {"thread_id": "run-checkpoint-resume-1"}}

    with pytest.raises(TransientProviderError):
        graph.invoke({}, config=cfg)
    assert tool_calls == 1
    assert model_calls == 1

    # Resume from checkpoint: tool_step must NOT re-run; only model_step runs.
    final_state = graph.invoke(Command(resume=True), config=cfg)
    assert tool_calls == 1
    assert model_calls == 2
    assert final_state["plan"] == "built_from:read_file:ok"
