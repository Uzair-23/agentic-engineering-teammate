from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from github_client import GitHubClient, GitHubClientConfig
from repo_tools.editing import ApplyEditsOutput
from repo_tools.schemas import ListRepositoryFilesOutput, ReadFileOutput, SearchCodeOutput
from structlog.typing import EventDict, Processor, WrappedLogger

from runner.auth import require_sandbox_token
from runner.config import SandboxManagerSettings, load_sandbox_settings
from runner.docker_adapter import DockerBackend, DockerSDKBackend
from runner.exceptions import SandboxEditError, SandboxError
from runner.manager import SandboxGitHubClient, SandboxManager
from runner.reaper import SandboxReaperLoop
from runner.schemas import (
    ApplyEditsRequest,
    CreateSandboxRequest,
    DestroySandboxResponse,
    DiffResponse,
    ErrorResponse,
    ExecRequest,
    ExecResponse,
    ExportChangedFilesRequest,
    ExportChangedFilesResponse,
    ListFilesRequest,
    ReadFileRequest,
    RunTestsRequest,
    RunTestsResponse,
    SandboxResponse,
    SearchRequest,
)

_LOGGER = structlog.get_logger("sandbox_worker.runner.api")
_SENSITIVE_KEY_SUBSTRINGS = ("token", "secret", "password", "api_key", "authorization", "content")


def _redact_event_dict(
    _logger: WrappedLogger,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    for key in list(event_dict.keys()):
        lowered = str(key).lower()
        if any(part in lowered for part in _SENSITIVE_KEY_SUBSTRINGS):
            event_dict[key] = "[REDACTED]"
    return event_dict


def configure_sandbox_logging(environment: str, log_level: str) -> None:
    """Configure structured logging for sandbox-manager (never logging secrets/file content)."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.format_exc_info,
        _redact_event_dict,
    ]
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if environment.lower() == "production"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric_level)
    structlog.reset_defaults()
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )


def _build_github_client(settings: SandboxManagerSettings) -> GitHubClient | None:
    if (
        settings.GITHUB_APP_ID is None
        or settings.GITHUB_APP_PRIVATE_KEY_PATH is None
        or not settings.GITHUB_APP_PRIVATE_KEY_PATH.is_file()
    ):
        return None
    return GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            api_base_url=settings.GITHUB_API_BASE_URL,
        )
    )


def _get_manager(request: Request) -> SandboxManager:
    manager: SandboxManager = request.app.state.sandbox_manager
    return manager


ManagerDep = Annotated[SandboxManager, Depends(_get_manager)]


def create_app(
    settings: SandboxManagerSettings | None = None,
    *,
    docker_backend: DockerBackend | None = None,
    github_client: SandboxGitHubClient | None = None,
) -> FastAPI:
    """Create the sandbox-manager FastAPI application."""
    resolved_settings = settings if settings is not None else load_sandbox_settings()
    api_token = resolved_settings.require_api_token()
    configure_sandbox_logging(resolved_settings.ENVIRONMENT, resolved_settings.LOG_LEVEL)

    backend = docker_backend if docker_backend is not None else DockerSDKBackend()
    managed_gh = (
        github_client if github_client is not None else _build_github_client(resolved_settings)
    )
    owns_gh = github_client is None and isinstance(managed_gh, GitHubClient)
    manager = SandboxManager(resolved_settings, backend, managed_gh)

    reaper = SandboxReaperLoop(
        backend,
        max_lifetime_minutes=resolved_settings.SANDBOX_MAX_LIFETIME_MINUTES,
        interval_seconds=resolved_settings.SANDBOX_REAPER_INTERVAL_SECONDS,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await reaper.start()
        try:
            yield
        finally:
            await reaper.stop()
            if owns_gh and isinstance(managed_gh, GitHubClient):
                await managed_gh.aclose()

    app = FastAPI(
        title="Sandbox Manager",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.api_token = api_token
    app.state.docker_backend = backend
    app.state.sandbox_manager = manager

    @app.exception_handler(SandboxEditError)
    async def _handle_edit_error(_request: Request, exc: SandboxEditError) -> JSONResponse:
        body = ErrorResponse(
            error_code=exc.error_code,
            message=str(exc),
            details=exc.failures,
        )
        return JSONResponse(body.model_dump(mode="json"), status_code=exc.http_status)

    @app.exception_handler(SandboxError)
    async def _handle_sandbox_error(_request: Request, exc: SandboxError) -> JSONResponse:
        body = ErrorResponse(error_code=exc.error_code, message=str(exc))
        return JSONResponse(body.model_dump(mode="json"), status_code=exc.http_status)

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        body = ErrorResponse(
            error_code="REQUEST_VALIDATION_ERROR",
            message="Request payload failed validation",
            details=[
                {"loc": [str(part) for part in err.get("loc", ())], "msg": err.get("msg", "")}
                for err in exc.errors()
            ],
        )
        return JSONResponse(body.model_dump(mode="json"), status_code=422)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready() -> JSONResponse:
        try:
            ok = await asyncio.to_thread(backend.ping)
        except Exception:
            ok = False
        if not ok:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"}, status_code=200)

    v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_sandbox_token)])

    @v1.post(
        "/sandboxes",
        response_model=SandboxResponse,
        status_code=201,
        responses={
            401: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            429: {"model": ErrorResponse},
        },
    )
    async def create_sandbox_endpoint(
        body: CreateSandboxRequest,
        mgr: ManagerDep,
    ) -> SandboxResponse:
        started = time.monotonic()
        info = await mgr.create_sandbox(
            run_id=body.run_id,
            task_id=body.task_id,
            installation_id=body.installation_id,
            owner=body.owner,
            name=body.name,
            base_sha=body.base_sha,
        )
        _LOGGER.info(
            "sandbox_api_call",
            run_id=info.run_id,
            operation="create_sandbox",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return SandboxResponse(
            run_id=info.run_id,
            task_id=info.task_id,
            branch_name=info.branch_name,
            base_sha=info.base_sha,
            status=info.status,
            created_at=info.created_at,
        )

    @v1.delete(
        "/sandboxes/{run_id}",
        response_model=DestroySandboxResponse,
        responses={401: {"model": ErrorResponse}},
    )
    async def destroy_sandbox_endpoint(
        run_id: str,
        mgr: ManagerDep,
    ) -> DestroySandboxResponse:
        started = time.monotonic()
        await mgr.destroy_sandbox(run_id)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="destroy_sandbox",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return DestroySandboxResponse(run_id=run_id, destroyed=True)

    @v1.get(
        "/sandboxes/{run_id}",
        response_model=SandboxResponse,
        responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def get_sandbox_endpoint(
        run_id: str,
        mgr: ManagerDep,
    ) -> SandboxResponse:
        started = time.monotonic()
        info = await mgr.get_sandbox(run_id)
        ws_bytes = await mgr.enforce_workspace_size_limit(info.run_id, info.container_id)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=info.run_id,
            operation="get_sandbox",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return SandboxResponse(
            run_id=info.run_id,
            task_id=info.task_id,
            branch_name=info.branch_name,
            base_sha=info.base_sha,
            status=info.status,
            created_at=info.created_at,
            workspace_size_bytes=ws_bytes,
        )

    @v1.post(
        "/sandboxes/{run_id}/list-files",
        response_model=ListRepositoryFilesOutput,
        responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def list_files_endpoint(
        run_id: str,
        mgr: ManagerDep,
        body: ListFilesRequest | None = None,
    ) -> ListRepositoryFilesOutput:
        started = time.monotonic()
        req = body or ListFilesRequest()
        out = await mgr.list_files(
            run_id, max_files=req.max_files, max_file_bytes=req.max_file_bytes
        )
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="list_files",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/read-file",
        response_model=ReadFileOutput,
        responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def read_file_endpoint(
        run_id: str,
        body: ReadFileRequest,
        mgr: ManagerDep,
    ) -> ReadFileOutput:
        started = time.monotonic()
        out = await mgr.read_file(
            run_id,
            relative_path=body.relative_path,
            start_line=body.start_line,
            end_line=body.end_line,
            max_lines=body.max_lines,
            max_bytes=body.max_bytes,
        )
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="read_file",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/search",
        response_model=SearchCodeOutput,
        responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def search_endpoint(
        run_id: str,
        body: SearchRequest,
        mgr: ManagerDep,
    ) -> SearchCodeOutput:
        started = time.monotonic()
        out = await mgr.search(
            run_id,
            query=body.query,
            fixed_strings=body.fixed_strings,
            case_sensitive=body.case_sensitive,
            glob=body.glob,
            max_results=body.max_results,
        )
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="search",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/apply-edits",
        response_model=ApplyEditsOutput,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def apply_edits_endpoint(
        run_id: str,
        body: ApplyEditsRequest,
        mgr: ManagerDep,
    ) -> ApplyEditsOutput:
        started = time.monotonic()
        raw_result: dict[str, Any] = await mgr.apply_edits(run_id, body)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="apply_edits",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return ApplyEditsOutput.model_validate(raw_result)

    @v1.post(
        "/sandboxes/{run_id}/diff",
        response_model=DiffResponse,
        responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}},
    )
    async def diff_endpoint(
        run_id: str,
        mgr: ManagerDep,
    ) -> DiffResponse:
        started = time.monotonic()
        out = await mgr.get_diff(run_id)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="diff",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/exec",
        response_model=ExecResponse,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def exec_endpoint(
        run_id: str,
        body: ExecRequest,
        mgr: ManagerDep,
    ) -> ExecResponse:
        started = time.monotonic()
        out = await mgr.exec_command(
            run_id,
            command=body.command,
            timeout_seconds=body.timeout_seconds,
        )
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="exec",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
            exit_code=out.exit_code,
            oom_killed=out.oom_killed,
            timed_out=out.timed_out,
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/run-tests",
        response_model=RunTestsResponse,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def run_tests_endpoint(
        run_id: str,
        body: RunTestsRequest,
        mgr: ManagerDep,
    ) -> RunTestsResponse:
        started = time.monotonic()
        out = await mgr.run_tests(run_id, body)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="run_tests",
            mode=body.mode,
            baseline=body.baseline,
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
            exit_code=out.exit_code,
            oom_killed=out.oom_killed,
            timed_out=out.timed_out,
            xml_parsed=out.xml_parsed,
        )
        return out

    @v1.post(
        "/sandboxes/{run_id}/export-changed-files",
        response_model=ExportChangedFilesResponse,
        responses={
            401: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            413: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
        },
    )
    async def export_changed_files_endpoint(
        run_id: str,
        body: ExportChangedFilesRequest,
        mgr: ManagerDep,
    ) -> ExportChangedFilesResponse:
        started = time.monotonic()
        out = await mgr.export_changed_files(run_id, body)
        _LOGGER.info(
            "sandbox_api_call",
            run_id=run_id,
            operation="export_changed_files",
            files_count=len(out.files),
            total_bytes=out.total_bytes,
            diff_hash=out.diff_hash,
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return out

    app.include_router(v1)
    return app
