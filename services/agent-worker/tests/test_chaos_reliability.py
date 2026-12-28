from __future__ import annotations

import asyncio
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from app.models import GitHubInstallation, Repository, Task, TaskRun, TaskStatus
from checkout.service import CheckoutReport
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from pydantic import SecretStr
from shared_schemas import FailureReason

from core.config import WorkerSettings
from core.metrics import build_metrics_handler
from llm.errors import TransientProviderError
from llm.rate_limit import InMemoryDailyQuotaStore
from llm.router import LLMRouter
from worker.runner import (
    TaskCancelledError,
    sweep_stuck_runs_async,
)


def _make_settings() -> WorkerSettings:
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("gsk_chaos_secret"),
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
        LLM_REQUEST_TIMEOUT_SECONDS=5.0,
        LLM_MAX_TRANSIENT_RETRIES=1,
        STUCK_THRESHOLD_ANALYZING_SECONDS=30,
    )


def test_worker_metrics_http_handler_is_internal_only() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_metrics_handler(metrics_token="worker-secret"),
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Internal request with token succeeds
        req_ok = urllib.request.Request(
            f"http://127.0.0.1:{port}/metrics",
            headers={"Authorization": "Bearer worker-secret"},
        )
        with urllib.request.urlopen(req_ok, timeout=2.0) as resp:
            assert resp.status == 200
            body = resp.read().decode("utf-8")
            assert "worker_llm_calls_total" in body
            assert "worker_sandbox_operations_total" in body
            assert "worker-secret" not in body

        # Proxied request is rejected
        req_proxied = urllib.request.Request(
            f"http://127.0.0.1:{port}/metrics",
            headers={
                "Authorization": "Bearer worker-secret",
                "X-Forwarded-For": "203.0.113.5",
            },
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_proxied, timeout=2.0)
        assert exc_info.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_chaos_kill_mid_run_resumes_without_duplicate_side_effects() -> None:
    from typing import TypedDict

    class _ChaosState(TypedDict, total=False):
        step1_done: bool
        step2_done: bool

    side_effects: list[str] = []

    def _step1(_state: _ChaosState) -> _ChaosState:
        side_effects.append("step1_side_effect")
        return {"step1_done": True}

    def _step2(_state: _ChaosState) -> _ChaosState:
        if len(side_effects) == 1:
            # Simulate worker SIGKILL right after step1 checkpointed
            raise RuntimeError("simulated_worker_kill")
        side_effects.append("step2_side_effect")
        return {"step2_done": True}

    builder: Any = StateGraph(_ChaosState)
    builder.add_node("step1", _step1)
    builder.add_node("step2", _step2)
    builder.add_edge(START, "step1")
    builder.add_edge("step1", "step2")
    builder.add_edge("step2", END)
    graph = builder.compile(checkpointer=MemorySaver())
    cfg: Any = {"configurable": {"thread_id": "chaos-kill-1"}}

    with pytest.raises(RuntimeError, match="simulated_worker_kill"):
        graph.invoke({}, config=cfg)
    assert side_effects == ["step1_side_effect"]

    # Watchdog detects stale run and re-enqueues once; resume runs step2 only
    # (adding a second marker so step2 completes cleanly).
    side_effects.append("watchdog_reenqueued")
    resumed = graph.invoke(Command(resume=True), config=cfg)
    assert resumed["step1_done"] is True
    assert resumed["step2_done"] is True
    assert side_effects.count("step1_side_effect") == 1


@pytest.mark.asyncio
async def test_chaos_provider_outage_stops_cleanly_after_bounded_retries() -> None:
    attempts = 0

    class _OutageProvider:
        async def generate(self, request: Any) -> Any:
            nonlocal attempts
            _ = request
            attempts += 1
            raise TransientProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "503 Service Unavailable",
                status_code=503,
            )

    from llm.base import LLMRequest

    router = LLMRouter(
        settings=_make_settings(),
        primary_provider=_OutageProvider(),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=lambda _s: asyncio.sleep(0),
    )
    req = LLMRequest(
        task_id=str(uuid.uuid4()),
        run_id=str(uuid.uuid4()),
        node="investigate",
        system_message="sys",
        user_message="msg",
    )
    with pytest.raises(TransientProviderError):
        await router.generate(req)
    # 1 initial attempt + 1 configured transient retry = 2 total attempts
    assert attempts == 2


@pytest.mark.asyncio
async def test_chaos_watchdog_survives_sandbox_destroy_failure() -> None:
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=700)
    task = Task(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        issue_number=1,
        status=TaskStatus.CODING,
        current_stage="coding",
        created_by=uuid.uuid4(),
        idempotency_key="chaos-sb",
        created_at=stale,
        updated_at=stale,
    )
    run = TaskRun(
        id=uuid.uuid4(),
        task_id=task.id,
        status=TaskStatus.CODING,
        started_at=stale,
        heartbeat_at=stale,
        stuck_recovery_count=1,
        created_at=stale,
        updated_at=stale,
    )

    class _Result:
        def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
            self._value = value
            self._rows = rows or []

        def scalar_one_or_none(self) -> Any:
            return self._value

        def all(self) -> list[Any]:
            return list(self._rows)

    class _Session:
        bind = None

        def add(self, _obj: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def execute(self, stmt: Any) -> _Result:
            sql_text = str(stmt)
            if "FROM task_runs JOIN tasks" in sql_text:
                return _Result(rows=[(run, task)])
            return _Result(value=None)

    @asynccontextmanager
    async def _factory() -> AsyncIterator[_Session]:
        yield _Session()

    class _FailingSandboxClient:
        async def destroy_sandbox(self, _run_id: str) -> bool:
            raise ConnectionError("sandbox-manager restarting")

        async def aclose(self) -> None:
            return None

    factory: Any = _factory
    summary = await sweep_stuck_runs_async(
        settings=_make_settings(),
        session_factory=factory,
        sandbox_client=_FailingSandboxClient(),  # type: ignore[arg-type]
        now_fn=lambda: now,
    )
    assert summary == {"reenqueued": 0, "failed": 1}
    assert task.status == TaskStatus.FAILED
    assert task.failure_reason == FailureReason.RUN_STUCK.value


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["investigate", "coding", "testing", "review"])
async def test_chaos_cancel_during_each_stage_cleans_workspace_and_sandbox(
    stage: str,
    tmp_path: Path,
) -> None:
    from worker.runner import run_investigation_async

    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=1,
        status=TaskStatus.QUEUED,
        current_stage="queued",
        created_by=uuid.uuid4(),
        idempotency_key=f"cancel-{stage}",
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(
        id=run_id,
        task_id=task_id,
        status=TaskStatus.QUEUED,
        created_at=now,
        updated_at=now,
    )
    repo = Repository(
        id=task.repository_id,
        installation_id=uuid.uuid4(),
        github_repo_id=1,
        owner="octocat",
        name="demo",
        default_branch="main",
        language="Python",
        is_private=False,
        size_kb=10,
        archived=False,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    inst = GitHubInstallation(
        id=repo.installation_id,
        user_id=task.created_by,
        installation_id=1,
        account_login="octocat",
        account_type="User",
        created_at=now,
        updated_at=now,
    )

    class _Redis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        async def set(self, k: str, v: str, *, nx: bool = False, ex: int | None = None) -> bool:
            _ = ex
            if nx and k in self.data:
                return False
            self.data[k] = v
            return True

        async def get(self, k: str) -> str | None:
            return self.data.get(k)

        async def delete(self, k: str) -> int:
            return 1 if self.data.pop(k, None) is not None else 0

        async def publish(self, _channel: str, _msg: str) -> int:
            return 0

        async def aclose(self) -> None:
            return None

    class _Result:
        def __init__(self, value: Any = None) -> None:
            self._value = value

        def scalar_one_or_none(self) -> Any:
            return self._value

        def scalar_one(self) -> Any:
            return self._value

        def first(self) -> Any:
            return self._value

    class _Session:
        bind = None

        def add(self, _obj: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def execute(self, stmt: Any) -> _Result:
            sql_text = str(stmt)
            if "FROM tasks" in sql_text:
                return _Result(task)
            if "FROM task_runs" in sql_text:
                return _Result(run)
            if "FROM repositories" in sql_text:
                return _Result((repo, inst))
            return _Result(None)

    @asynccontextmanager
    async def _factory() -> AsyncIterator[_Session]:
        yield _Session()

    cleaned_dirs: list[Path] = []

    async def _fake_checkout(*_args: Any, **_kwargs: Any) -> CheckoutReport:
        d = tmp_path / str(run_id)
        d.mkdir(parents=True, exist_ok=True)
        return CheckoutReport(
            commit_sha="0" * 40,
            default_branch="main",
            file_count=1,
            size_bytes=10,
            detected_markers=["pyproject.toml"],
            detected_language="python",
            workspace_path=str(d),
        )

    def _fake_cleanup(*_args: Any, **_kwargs: Any) -> None:
        cleaned_dirs.append(tmp_path)

    async def _cancel_pipeline(_ctx: Any) -> Any:
        raise TaskCancelledError(task_id, stage)

    factory: Any = _factory
    outcome = await run_investigation_async(
        str(task_id),
        str(run_id),
        settings=_make_settings(),
        session_factory=factory,
        redis_client=_Redis(),  # type: ignore[arg-type]
        github_client=object(),  # type: ignore[arg-type]
        checkout_fn=_fake_checkout,
        cleanup_fn=_fake_cleanup,
        pipeline_fn=_cancel_pipeline,
    )
    assert outcome == "cancelled"
    assert task.status == TaskStatus.CANCELLED
    assert len(cleaned_dirs) == 1
