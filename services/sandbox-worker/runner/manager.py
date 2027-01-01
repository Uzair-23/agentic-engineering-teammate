from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import structlog
from github_client import GitHubRepository
from repo_tools.schemas import (
    ListRepositoryFilesOutput,
    ReadFileOutput,
    SearchCodeOutput,
)
from repo_tools.security import is_ignored_dir, is_sensitive_path
from shared_schemas.coding import CodeDiffFileStat, compute_canonical_hash
from shared_schemas.command_policy import CommandPolicyError, ensure_allowed_command
from shared_schemas.testing import TestCounts, TestFailure

from runner.config import SandboxManagerSettings
from runner.deps_parser import is_requirement_file_path, parse_requirements_from_files
from runner.docker_adapter import ContainerSpec, DockerBackend, ExecOutput
from runner.exceptions import (
    SandboxCheckoutError,
    SandboxCommandPolicyError,
    SandboxConcurrencyLimitError,
    SandboxConflictError,
    SandboxEditError,
    SandboxError,
    SandboxNotFoundError,
    SandboxStateMismatchError,
    SandboxTimeoutError,
    SandboxToolError,
    SandboxValidationError,
    SandboxWorkspaceLimitError,
)
from runner.policy_audit import (
    EXPECTED_SANDBOX_USER,
    LABEL_BASE_SHA,
    LABEL_BRANCH,
    LABEL_CREATED_AT,
    LABEL_MANAGED,
    LABEL_RUN_ID,
    LABEL_TASK_ID,
    audit_container_policy,
)
from runner.schemas import (
    ApplyEditsRequest,
    DiffFileStat,
    DiffResponse,
    ExecResponse,
    ExportChangedFilesRequest,
    ExportChangedFilesResponse,
    ExportedFileEntry,
    ResourceUsageSnapshot,
    RunTestsRequest,
    RunTestsResponse,
)
from runner.test_runner import (
    JUNIT_XML_FIXED_PATH,
    build_pytest_argv,
    parse_junit_xml,
    parse_pytest_text_fallback,
)

_LOGGER = structlog.get_logger("sandbox_worker.runner.manager")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class SandboxGitHubClient(Protocol):
    """Minimal GitHub client interface needed by SandboxManager."""

    async def get_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
    ) -> GitHubRepository: ...

    async def get_scoped_installation_token(
        self,
        installation_id: int,
        *,
        repository: str,
        permissions: dict[str, str] | None = None,
    ) -> str: ...


@dataclass(frozen=True)
class SandboxInfo:
    """Metadata describing an active managed sandbox discovered from Docker labels."""

    run_id: str
    task_id: str
    branch_name: str
    base_sha: str
    container_id: str
    volume_name: str
    created_at: datetime
    status: str


@dataclass(frozen=True)
class RawExecResult:
    """Result of executing a command inside a sandbox container."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    oom_killed: bool
    timed_out: bool


def validate_run_id(run_id: str) -> str:
    """Validate run_id for safe use in Docker labels, container names, and volume names."""
    stripped = run_id.strip()
    if not stripped or not _SAFE_ID_RE.fullmatch(stripped) or ".." in stripped:
        raise SandboxValidationError(f"Invalid run_id: {run_id!r}")
    return stripped


def validate_task_id(task_id: str) -> str:
    """Validate task_id for safe use in Docker labels and branch names."""
    stripped = task_id.strip()
    if not stripped or not _SAFE_ID_RE.fullmatch(stripped) or ".." in stripped:
        raise SandboxValidationError(f"Invalid task_id: {task_id!r}")
    return stripped


def validate_repo_owner_name(owner: str, name: str) -> tuple[str, str]:
    """Validate GitHub repository owner and name segments."""
    clean_owner = owner.strip()
    clean_name = name.strip()
    if (
        not clean_owner
        or clean_owner in {".", ".."}
        or not _SAFE_REPO_SEGMENT_RE.fullmatch(clean_owner)
    ):
        raise SandboxValidationError(f"Invalid repository owner: {owner!r}")
    if (
        not clean_name
        or clean_name in {".", ".."}
        or not _SAFE_REPO_SEGMENT_RE.fullmatch(clean_name)
    ):
        raise SandboxValidationError(f"Invalid repository name: {name!r}")
    return clean_owner, clean_name


def validate_base_sha(base_sha: str) -> str:
    """Validate a 40-character commit SHA."""
    normalized = base_sha.strip().lower()
    if not _SHA_RE.fullmatch(normalized):
        raise SandboxValidationError("base_sha must be a 40-character hexadecimal SHA")
    return normalized


def derive_branch_name(task_id: str, run_id: str) -> str:
    """Build deterministic task/run branch name `agent/<task-short>-<run-short>`."""
    task_short = re.sub(r"[^a-z0-9]", "", task_id.lower())[:8] or "task"
    run_short = re.sub(r"[^a-z0-9]", "", run_id.lower())[:8] or "run"
    return f"agent/{task_short}-{run_short}"


def volume_name_for_run(run_id: str) -> str:
    """Derive deterministic Docker volume name for a sandbox run."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    return f"agentic-ws-{safe}"


def deps_volume_name_for_run(run_id: str) -> str:
    """Derive deterministic Docker volume name for a run's third-party deps."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    return f"agentic-deps-{safe}"


def deps_installer_container_name_for_run(run_id: str) -> str:
    """Derive deterministic Docker container name for a one-shot deps installer."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    return f"agentic-deps-install-{safe}"


def sandbox_container_name_for_run(run_id: str) -> str:
    """Derive deterministic Docker container name for a sandbox run."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    return f"agentic-sbx-{safe}"


def checkout_container_name_for_run(run_id: str) -> str:
    """Derive deterministic Docker container name for a one-shot checkout."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    return f"agentic-checkout-{safe}"


def _parse_cgroup_oom_counters(raw_text: str) -> tuple[int, int]:
    """Parse (oom_kill, oom) counters from /sys/fs/cgroup/memory.events."""
    oom_kill = 0
    oom = 0
    for line in raw_text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].isdigit():
            if parts[0] == "oom_kill":
                oom_kill = int(parts[1])
            elif parts[0] == "oom":
                oom = int(parts[1])
    return oom_kill, oom


def _parse_iso_datetime(raw: str | None) -> datetime:
    if raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _truncate_output_streams(
    stdout_bytes: bytes,
    stderr_bytes: bytes,
    *,
    max_total_bytes: int,
) -> tuple[str, str, bool]:
    if len(stdout_bytes) + len(stderr_bytes) <= max_total_bytes:
        return (
            stdout_bytes.decode("utf-8", errors="replace"),
            stderr_bytes.decode("utf-8", errors="replace"),
            False,
        )
    stdout_slice = stdout_bytes[:max_total_bytes]
    remaining = max(0, max_total_bytes - len(stdout_slice))
    stderr_slice = stderr_bytes[:remaining]
    return (
        stdout_slice.decode("utf-8", errors="replace"),
        stderr_slice.decode("utf-8", errors="replace"),
        True,
    )


def _extract_resource_usage(stats: dict[str, Any]) -> ResourceUsageSnapshot:
    mem_stats = stats.get("memory_stats") or {}
    cpu_stats = stats.get("cpu_stats") or {}
    cpu_usage = cpu_stats.get("cpu_usage") or {}
    pids_stats = stats.get("pids_stats") or {}

    def _opt_int(val: Any) -> int | None:
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else None

    return ResourceUsageSnapshot(
        memory_usage_bytes=_opt_int(mem_stats.get("usage")),
        memory_limit_bytes=_opt_int(mem_stats.get("limit")),
        cpu_total_usage_ns=_opt_int(cpu_usage.get("total_usage")),
        pids_current=_opt_int(pids_stats.get("current")),
    )


def _is_safe_untracked_diff_path(rel_path: str) -> bool:
    parts = [p for p in rel_path.split("/") if p]
    if not parts:
        return False
    if any(is_ignored_dir(part) for part in parts[:-1]):
        return False
    if is_ignored_dir(parts[-1]):
        return False
    return not is_sensitive_path(rel_path)


class SandboxManager:
    """Stateless Docker-backed sandbox lifecycle manager."""

    def __init__(
        self,
        settings: SandboxManagerSettings,
        docker_backend: DockerBackend,
        github_client: SandboxGitHubClient | None = None,
    ) -> None:
        self._settings = settings
        self._docker = docker_backend
        self._github = github_client

    @property
    def settings(self) -> SandboxManagerSettings:
        return self._settings

    def _sandbox_environment(
        self,
        *,
        deps_mounted: bool = False,
        has_src_layout: bool = False,
    ) -> dict[str, str]:
        py_paths: list[str] = []
        if deps_mounted:
            py_paths.append("/deps")
        py_paths.append("/workspace")
        if has_src_layout:
            py_paths.append("/workspace/src")
        return {
            "PATH": "/opt/sandbox-venv/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": "/tmp",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": ":".join(py_paths),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "RUFF_CACHE_DIR": "/tmp/.ruff_cache",
        }

    def _build_sandbox_spec(
        self,
        *,
        run_id: str,
        task_id: str,
        base_sha: str,
        branch_name: str,
        volume_name: str,
        created_at: datetime,
        deps_volume_name: str | None = None,
        has_src_layout: bool = False,
    ) -> ContainerSpec:
        mem_bytes = self._settings.SANDBOX_MEMORY_MB * 1024 * 1024
        fsize_bytes = self._settings.SANDBOX_FSIZE_LIMIT_MB * 1024 * 1024
        nano_cpus = int(self._settings.SANDBOX_CPUS * 1_000_000_000)
        mounts: list[dict[str, Any]] = [
            {
                "type": "volume",
                "source": volume_name,
                "target": "/workspace",
                "read_only": False,
            }
        ]
        if deps_volume_name is not None:
            mounts.append(
                {
                    "type": "volume",
                    "source": deps_volume_name,
                    "target": "/deps",
                    "read_only": True,
                }
            )
        return ContainerSpec(
            image=self._settings.SANDBOX_PYTHON_IMAGE,
            name=sandbox_container_name_for_run(run_id),
            command=["sleep", "infinity"],
            user=EXPECTED_SANDBOX_USER,
            working_dir="/workspace",
            environment=self._sandbox_environment(
                deps_mounted=deps_volume_name is not None,
                has_src_layout=has_src_layout,
            ),
            labels={
                LABEL_MANAGED: "true",
                "agentic.kind": "sandbox",
                LABEL_RUN_ID: run_id,
                LABEL_TASK_ID: task_id,
                LABEL_CREATED_AT: created_at.isoformat(),
                LABEL_BASE_SHA: base_sha,
                LABEL_BRANCH: branch_name,
            },
            network_mode="none",
            read_only=True,
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            tmpfs={"/tmp": f"rw,noexec,nosuid,size={self._settings.SANDBOX_TMPFS_MB}m"},
            mounts=mounts,
            init=True,
            mem_limit_bytes=mem_bytes,
            memswap_limit_bytes=mem_bytes,
            nano_cpus=nano_cpus,
            pids_limit=self._settings.SANDBOX_PIDS_LIMIT,
            ulimits=[
                {
                    "name": "nofile",
                    "soft": self._settings.SANDBOX_NOFILE_LIMIT,
                    "hard": self._settings.SANDBOX_NOFILE_LIMIT,
                },
                {
                    "name": "nproc",
                    "soft": self._settings.SANDBOX_PIDS_LIMIT,
                    "hard": self._settings.SANDBOX_PIDS_LIMIT,
                },
                {
                    "name": "fsize",
                    "soft": fsize_bytes,
                    "hard": fsize_bytes,
                },
            ],
        )

    async def list_active_sandboxes(self) -> list[SandboxInfo]:
        """Discover all managed sandbox containers via Docker labels."""
        containers = await asyncio.to_thread(
            self._docker.list_containers,
            all_containers=True,
            label_filters=[f"{LABEL_MANAGED}=true", "agentic.kind=sandbox"],
        )
        results: list[SandboxInfo] = []
        for attrs in containers:
            labels = (attrs.get("Config") or {}).get("Labels") or {}
            run_id = str(labels.get(LABEL_RUN_ID) or "")
            if not run_id:
                continue
            state = attrs.get("State") or {}
            results.append(
                SandboxInfo(
                    run_id=run_id,
                    task_id=str(labels.get(LABEL_TASK_ID) or ""),
                    branch_name=str(labels.get(LABEL_BRANCH) or ""),
                    base_sha=str(labels.get(LABEL_BASE_SHA) or ""),
                    container_id=str(attrs.get("Id") or ""),
                    volume_name=volume_name_for_run(run_id),
                    created_at=_parse_iso_datetime(labels.get(LABEL_CREATED_AT)),
                    status=str(state.get("Status") or "unknown"),
                )
            )
        return results

    async def get_sandbox(self, run_id: str) -> SandboxInfo:
        """Look up a managed sandbox by run_id label, enforcing max lifetime."""
        clean_run_id = validate_run_id(run_id)
        containers = await asyncio.to_thread(
            self._docker.list_containers,
            all_containers=True,
            label_filters=[
                f"{LABEL_MANAGED}=true",
                "agentic.kind=sandbox",
                f"{LABEL_RUN_ID}={clean_run_id}",
            ],
        )
        if not containers:
            raise SandboxNotFoundError(f"Sandbox not found for run_id={clean_run_id!r}")

        attrs = containers[0]
        labels = (attrs.get("Config") or {}).get("Labels") or {}
        created_at = _parse_iso_datetime(labels.get(LABEL_CREATED_AT))
        max_age = timedelta(minutes=self._settings.SANDBOX_MAX_LIFETIME_MINUTES)
        if datetime.now(UTC) - created_at > max_age:
            await self.destroy_sandbox(clean_run_id)
            raise SandboxTimeoutError(
                f"Sandbox for run_id={clean_run_id!r} exceeded max lifetime and was destroyed"
            )

        state = attrs.get("State") or {}
        return SandboxInfo(
            run_id=clean_run_id,
            task_id=str(labels.get(LABEL_TASK_ID) or ""),
            branch_name=str(labels.get(LABEL_BRANCH) or ""),
            base_sha=str(labels.get(LABEL_BASE_SHA) or ""),
            container_id=str(attrs.get("Id") or ""),
            volume_name=volume_name_for_run(clean_run_id),
            created_at=created_at,
            status=str(state.get("Status") or "unknown"),
        )

    async def _preflight_capacity_and_uniqueness(self, clean_run_id: str) -> None:
        existing = await self.list_active_sandboxes()
        if any(sbx.run_id == clean_run_id for sbx in existing):
            raise SandboxConflictError(f"Sandbox already exists for run_id={clean_run_id!r}")
        if len(existing) >= self._settings.SANDBOX_MAX_CONCURRENT:
            raise SandboxConcurrencyLimitError(
                f"Maximum concurrent sandboxes ({self._settings.SANDBOX_MAX_CONCURRENT}) reached"
            )

    async def _run_oneshot_checkout(
        self,
        *,
        run_id: str,
        owner: str,
        name: str,
        base_sha: str,
        volume_name: str,
        token: str,
        created_at: datetime,
    ) -> dict[str, Any]:
        checkout_spec = ContainerSpec(
            image=self._settings.SANDBOX_CHECKOUT_IMAGE,
            name=checkout_container_name_for_run(run_id),
            command=[
                "--owner",
                owner,
                "--name",
                name,
                "--base-sha",
                base_sha,
                "--workspace",
                "/workspace",
                "--max-files",
                str(self._settings.REPO_MAX_FILE_COUNT),
                "--max-size-mb",
                str(self._settings.REPO_MAX_SIZE_MB),
                "--timeout-seconds",
                str(self._settings.CHECKOUT_TIMEOUT_SECONDS),
            ],
            user=EXPECTED_SANDBOX_USER,
            working_dir="/workspace",
            environment={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GITHUB_CLONE_TOKEN": token,
            },
            labels={
                LABEL_MANAGED: "true",
                "agentic.kind": "checkout",
                LABEL_RUN_ID: run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
            network_mode="bridge",
            read_only=True,
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            tmpfs={"/tmp": f"rw,noexec,nosuid,size={self._settings.SANDBOX_TMPFS_MB}m"},
            mounts=[
                {
                    "type": "volume",
                    "source": volume_name,
                    "target": "/workspace",
                    "read_only": False,
                }
            ],
            init=True,
            mem_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            memswap_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            nano_cpus=int(self._settings.SANDBOX_CPUS * 1_000_000_000),
            pids_limit=self._settings.SANDBOX_PIDS_LIMIT,
            ulimits=[
                {
                    "name": "nofile",
                    "soft": self._settings.SANDBOX_NOFILE_LIMIT,
                    "hard": self._settings.SANDBOX_NOFILE_LIMIT,
                },
                {
                    "name": "nproc",
                    "soft": self._settings.SANDBOX_PIDS_LIMIT,
                    "hard": self._settings.SANDBOX_PIDS_LIMIT,
                },
            ],
        )

        container_id = await asyncio.to_thread(
            self._docker.create_and_start_container, checkout_spec
        )
        try:
            exit_code = await asyncio.to_thread(
                self._docker.wait_container,
                container_id,
                timeout_seconds=self._settings.CHECKOUT_TIMEOUT_SECONDS + 10.0,
            )
            stdout_bytes, stderr_bytes = await asyncio.to_thread(
                self._docker.get_container_logs,
                container_id,
            )
            stdout_text = stdout_bytes.decode("utf-8", errors="replace").replace(
                token, "[REDACTED]"
            )
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").replace(
                token, "[REDACTED]"
            )
            if exit_code != 0:
                raise SandboxCheckoutError(
                    f"One-shot checkout failed (exit {exit_code}): {stderr_text or stdout_text}"
                )
            try:
                parsed = json.loads(stdout_text.strip().splitlines()[-1])
                if isinstance(parsed, dict):
                    return parsed
            except (IndexError, ValueError):
                pass
            return {"commit_sha": base_sha}
        except SandboxError:
            raise
        except Exception as exc:
            msg = str(exc).replace(token, "[REDACTED]")
            raise SandboxCheckoutError(f"One-shot checkout container error: {msg}") from exc
        finally:
            await asyncio.to_thread(self._docker.remove_container, container_id, force=True)

    async def _inspect_manifest_files_in_volume(
        self,
        *,
        run_id: str,
        volume_name: str,
        created_at: datetime,
    ) -> tuple[dict[str, str], bool]:
        """Read pyproject.toml / requirements*.txt and src/ layout without executing repo code."""
        inspect_script = (
            "import json, pathlib\n"
            "ws = pathlib.Path('/workspace')\n"
            "out = {}\n"
            "req_dir = ws / 'requirements'\n"
            "extra = sorted(req_dir.glob('*.txt')) if req_dir.is_dir() else []\n"
            "for p in [ws / 'pyproject.toml', *sorted(ws.glob('requirements*.txt')), *extra]:\n"
            "    if p.is_file() and not p.is_symlink() and p.stat().st_size <= 262144:\n"
            "        key = p.relative_to(ws).as_posix()\n"
            "        out[key] = p.read_text(encoding='utf-8', errors='replace')\n"
            "print(json.dumps({'files': out, 'has_src': (ws / 'src').is_dir()}))\n"
        )
        spec = ContainerSpec(
            image=self._settings.SANDBOX_PYTHON_IMAGE,
            name=f"agentic-deps-inspect-{re.sub(r'[^A-Za-z0-9_.-]', '-', run_id)}",
            command=["python", "-c", inspect_script],
            user=EXPECTED_SANDBOX_USER,
            working_dir="/workspace",
            environment={"HOME": "/tmp", "PYTHONDONTWRITEBYTECODE": "1"},
            labels={
                LABEL_MANAGED: "true",
                "agentic.kind": "deps-inspect",
                LABEL_RUN_ID: run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
            network_mode="none",
            read_only=True,
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            tmpfs={"/tmp": f"rw,noexec,nosuid,size={self._settings.SANDBOX_TMPFS_MB}m"},
            mounts=[
                {
                    "type": "volume",
                    "source": volume_name,
                    "target": "/workspace",
                    "read_only": True,
                }
            ],
            init=True,
            mem_limit_bytes=256 * 1024 * 1024,
            memswap_limit_bytes=256 * 1024 * 1024,
            nano_cpus=int(self._settings.SANDBOX_CPUS * 1_000_000_000),
            pids_limit=32,
            ulimits=[
                {"name": "nofile", "soft": 128, "hard": 128},
                {"name": "nproc", "soft": 32, "hard": 32},
            ],
        )
        cid = await asyncio.to_thread(self._docker.create_and_start_container, spec)
        try:
            exit_code = await asyncio.to_thread(
                self._docker.wait_container, cid, timeout_seconds=15.0
            )
            stdout_b, _ = await asyncio.to_thread(self._docker.get_container_logs, cid)
            if exit_code != 0 or not stdout_b.strip():
                return {}, False
            parsed = json.loads(stdout_b.decode("utf-8", errors="replace").splitlines()[-1])
            files = {
                k: v
                for k, v in (parsed.get("files") or {}).items()
                if is_requirement_file_path(k) and isinstance(v, str)
            }
            return files, bool(parsed.get("has_src"))
        except Exception:
            return {}, False
        finally:
            await asyncio.to_thread(self._docker.remove_container, cid, force=True)

    async def _run_oneshot_deps_install(
        self,
        *,
        run_id: str,
        deps_volume_name: str,
        requirements: list[str],
        created_at: datetime,
    ) -> None:
        """Install wheels into per-run deps volume via egress-proxy only (--only-binary=:all:)."""
        proxy_url = self._settings.SANDBOX_EGRESS_PROXY_URL
        fsize_bytes = self._settings.SANDBOX_DEPS_MAX_MB * 1024 * 1024
        spec = ContainerSpec(
            image=self._settings.SANDBOX_PYTHON_IMAGE,
            name=deps_installer_container_name_for_run(run_id),
            command=[
                "/usr/local/bin/python",
                "-m",
                "pip",
                "install",
                "--target",
                "/deps",
                "--only-binary=:all:",
                "--no-input",
                "--disable-pip-version-check",
                *requirements,
            ],
            user=EXPECTED_SANDBOX_USER,
            working_dir="/deps",
            environment={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "PIP_NO_CACHE_DIR": "1",
                "HTTP_PROXY": proxy_url,
                "HTTPS_PROXY": proxy_url,
                "http_proxy": proxy_url,
                "https_proxy": proxy_url,
                "NO_PROXY": "",
            },
            labels={
                LABEL_MANAGED: "true",
                "agentic.kind": "deps-install",
                LABEL_RUN_ID: run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
            network_mode=self._settings.SANDBOX_DEPS_NETWORK,
            read_only=True,
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            tmpfs={"/tmp": f"rw,noexec,nosuid,size={self._settings.SANDBOX_TMPFS_MB}m"},
            mounts=[
                {
                    "type": "volume",
                    "source": deps_volume_name,
                    "target": "/deps",
                    "read_only": False,
                }
            ],
            init=True,
            mem_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            memswap_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            nano_cpus=int(self._settings.SANDBOX_CPUS * 1_000_000_000),
            pids_limit=self._settings.SANDBOX_PIDS_LIMIT,
            ulimits=[
                {
                    "name": "nofile",
                    "soft": self._settings.SANDBOX_NOFILE_LIMIT,
                    "hard": self._settings.SANDBOX_NOFILE_LIMIT,
                },
                {
                    "name": "nproc",
                    "soft": self._settings.SANDBOX_PIDS_LIMIT,
                    "hard": self._settings.SANDBOX_PIDS_LIMIT,
                },
                {"name": "fsize", "soft": fsize_bytes, "hard": fsize_bytes},
            ],
        )
        cid = await asyncio.to_thread(self._docker.create_and_start_container, spec)
        try:
            exit_code = await asyncio.to_thread(
                self._docker.wait_container,
                cid,
                timeout_seconds=self._settings.SANDBOX_DEPS_INSTALL_TIMEOUT_SECONDS,
            )
            stdout_b, stderr_b = await asyncio.to_thread(self._docker.get_container_logs, cid)
            if exit_code != 0:
                err_msg = (
                    stderr_b.decode("utf-8", errors="replace").strip()
                    or stdout_b.decode("utf-8", errors="replace").strip()
                )
                raise SandboxToolError(
                    f"One-shot dependency install failed (exit {exit_code}): {err_msg[:500]}",
                    error_code="DEPS_INSTALL_FAILED",
                    http_status=422,
                )
        finally:
            await asyncio.to_thread(self._docker.remove_container, cid, force=True)

    async def _launch_and_audit_sandbox(
        self,
        *,
        run_id: str,
        task_id: str,
        base_sha: str,
        volume_name: str,
        created_at: datetime,
        deps_volume_name: str | None = None,
        has_src_layout: bool = False,
    ) -> SandboxInfo:
        branch_name = derive_branch_name(task_id, run_id)
        spec = self._build_sandbox_spec(
            run_id=run_id,
            task_id=task_id,
            base_sha=base_sha,
            branch_name=branch_name,
            volume_name=volume_name,
            created_at=created_at,
            deps_volume_name=deps_volume_name,
            has_src_layout=has_src_layout,
        )
        container_id = await asyncio.to_thread(self._docker.create_and_start_container, spec)

        # Mandatory pre-exec security policy audit before any exec inside the sandbox.
        attrs = await asyncio.to_thread(self._docker.inspect_container, container_id)
        audit_container_policy(
            attrs,
            expected_volume_name=volume_name,
            expected_run_id=run_id,
            expected_image=self._settings.SANDBOX_PYTHON_IMAGE,
            expected_deps_volume_name=deps_volume_name,
        )

        # Create the task/run branch from base_sha with hooks and fsmonitor disabled.
        branch_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            container_id,
            [
                "git",
                "-C",
                "/workspace",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "checkout",
                "-b",
                branch_name,
                base_sha,
            ],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if branch_out.exit_code != 0:
            err = branch_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxCheckoutError(
                f"Failed to create branch {branch_name!r} from {base_sha}: {err}"
            )

        return SandboxInfo(
            run_id=run_id,
            task_id=task_id,
            branch_name=branch_name,
            base_sha=base_sha,
            container_id=container_id,
            volume_name=volume_name,
            created_at=created_at,
            status="running",
        )

    async def create_sandbox(
        self,
        *,
        run_id: str,
        task_id: str,
        installation_id: int,
        owner: str,
        name: str,
        base_sha: str,
    ) -> SandboxInfo:
        """Provision an isolated per-run sandbox container with depth-1 checkout at base_sha."""
        started = time.monotonic()
        clean_run_id = validate_run_id(run_id)
        clean_task_id = validate_task_id(task_id)
        clean_owner, clean_name = validate_repo_owner_name(owner, name)
        clean_sha = validate_base_sha(base_sha)
        if installation_id < 1:
            raise SandboxValidationError("installation_id must be >= 1")
        if self._github is None:
            raise SandboxCheckoutError("GitHub client is not configured for create_sandbox")

        await self._preflight_capacity_and_uniqueness(clean_run_id)

        repo_meta = await self._github.get_repository(installation_id, clean_owner, clean_name)
        max_kb = self._settings.REPO_MAX_SIZE_MB * 1024
        if repo_meta.size_kb > max_kb:
            raise SandboxCheckoutError(
                f"Repository size ({repo_meta.size_kb} KB) exceeds limit ({max_kb} KB)"
            )

        token = await self._github.get_scoped_installation_token(
            installation_id,
            repository=clean_name,
            permissions={"contents": "read"},
        )

        created_at = datetime.now(UTC)
        volume_name = volume_name_for_run(clean_run_id)
        await asyncio.to_thread(
            self._docker.create_volume,
            volume_name,
            labels={
                LABEL_MANAGED: "true",
                LABEL_RUN_ID: clean_run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
        )

        try:
            await self._run_oneshot_checkout(
                run_id=clean_run_id,
                owner=clean_owner,
                name=clean_name,
                base_sha=clean_sha,
                volume_name=volume_name,
                token=token,
                created_at=created_at,
            )
            deps_volume_name: str | None = None
            has_src_layout = False
            if self._settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED:
                manifest_files, has_src_layout = await self._inspect_manifest_files_in_volume(
                    run_id=clean_run_id,
                    volume_name=volume_name,
                    created_at=created_at,
                )
                requirements = parse_requirements_from_files(manifest_files)
                if requirements:
                    deps_volume_name = deps_volume_name_for_run(clean_run_id)
                    await asyncio.to_thread(
                        self._docker.create_volume,
                        deps_volume_name,
                        labels={
                            LABEL_MANAGED: "true",
                            LABEL_RUN_ID: clean_run_id,
                            LABEL_CREATED_AT: created_at.isoformat(),
                        },
                    )
                    await self._run_oneshot_deps_install(
                        run_id=clean_run_id,
                        deps_volume_name=deps_volume_name,
                        requirements=requirements,
                        created_at=created_at,
                    )
            info = await self._launch_and_audit_sandbox(
                run_id=clean_run_id,
                task_id=clean_task_id,
                base_sha=clean_sha,
                volume_name=volume_name,
                created_at=created_at,
                deps_volume_name=deps_volume_name,
                has_src_layout=has_src_layout,
            )
            if deps_volume_name is not None:
                await self.enforce_deps_size_limit(clean_run_id, info.container_id)
        except Exception:
            await self.destroy_sandbox(clean_run_id)
            raise

        _LOGGER.info(
            "sandbox_created",
            run_id=clean_run_id,
            operation="create_sandbox",
            duration_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        return info

    async def create_sample_sandbox_for_selftest(
        self,
        *,
        run_id: str,
        task_id: str,
        sample_files: dict[str, str],
    ) -> SandboxInfo:
        """Create a real hardened sandbox seeded with a local sample git repository.

        Used strictly by `runner.selftest` without external network or GitHub tokens.
        """
        clean_run_id = validate_run_id(run_id)
        clean_task_id = validate_task_id(task_id)
        await self._preflight_capacity_and_uniqueness(clean_run_id)

        created_at = datetime.now(UTC)
        volume_name = volume_name_for_run(clean_run_id)
        await asyncio.to_thread(
            self._docker.create_volume,
            volume_name,
            labels={
                LABEL_MANAGED: "true",
                LABEL_RUN_ID: clean_run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
        )

        seed_script = (
            "import json, os, pathlib, subprocess, sys\n"
            "files = json.loads(sys.argv[1])\n"
            "ws = pathlib.Path('/workspace')\n"
            "for rel, content in files.items():\n"
            "    p = ws / rel\n"
            "    p.parent.mkdir(parents=True, exist_ok=True)\n"
            "    p.write_text(content, encoding='utf-8')\n"
            "env = {**os.environ, 'GIT_AUTHOR_NAME': 'Selftest', "
            "'GIT_AUTHOR_EMAIL': 'selftest@example.com', "
            "'GIT_COMMITTER_NAME': 'Selftest', "
            "'GIT_COMMITTER_EMAIL': 'selftest@example.com'}\n"
            "def g(*args):\n"
            "    r = subprocess.run(['git', '-C', '/workspace', '-c', 'core.hooksPath=/dev/null', "
            "*args], env=env, capture_output=True, text=True)\n"
            "    if r.returncode != 0:\n"
            "        raise RuntimeError(r.stderr)\n"
            "    return r.stdout.strip()\n"
            "g('init', '-b', 'main')\n"
            "g('add', '.')\n"
            "g('commit', '-m', 'sample base commit')\n"
            "print(g('rev-parse', 'HEAD'))\n"
        )
        seeder_spec = ContainerSpec(
            image=self._settings.SANDBOX_PYTHON_IMAGE,
            name=checkout_container_name_for_run(clean_run_id),
            command=["python", "-c", seed_script, json.dumps(sample_files)],
            user=EXPECTED_SANDBOX_USER,
            working_dir="/workspace",
            environment=self._sandbox_environment(),
            labels={
                LABEL_MANAGED: "true",
                "agentic.kind": "selftest-seed",
                LABEL_RUN_ID: clean_run_id,
                LABEL_CREATED_AT: created_at.isoformat(),
            },
            network_mode="none",
            read_only=True,
            privileged=False,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            tmpfs={"/tmp": f"rw,noexec,nosuid,size={self._settings.SANDBOX_TMPFS_MB}m"},
            mounts=[
                {
                    "type": "volume",
                    "source": volume_name,
                    "target": "/workspace",
                    "read_only": False,
                }
            ],
            init=True,
            mem_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            memswap_limit_bytes=self._settings.SANDBOX_MEMORY_MB * 1024 * 1024,
            nano_cpus=int(self._settings.SANDBOX_CPUS * 1_000_000_000),
            pids_limit=self._settings.SANDBOX_PIDS_LIMIT,
            ulimits=[],
        )

        seeder_id = await asyncio.to_thread(self._docker.create_and_start_container, seeder_spec)
        try:
            rc = await asyncio.to_thread(
                self._docker.wait_container, seeder_id, timeout_seconds=30.0
            )
            out_b, err_b = await asyncio.to_thread(self._docker.get_container_logs, seeder_id)
            if rc != 0:
                raise SandboxCheckoutError(
                    f"Selftest workspace seed failed: {err_b.decode('utf-8', errors='replace')}"
                )
            base_sha = validate_base_sha(out_b.decode("utf-8", errors="replace").strip())
        finally:
            await asyncio.to_thread(self._docker.remove_container, seeder_id, force=True)

        try:
            return await self._launch_and_audit_sandbox(
                run_id=clean_run_id,
                task_id=clean_task_id,
                base_sha=base_sha,
                volume_name=volume_name,
                created_at=created_at,
            )
        except Exception:
            await self.destroy_sandbox(clean_run_id)
            raise

    async def destroy_sandbox(self, run_id: str) -> None:
        """Idempotently remove all labeled containers and volumes for a run."""
        clean_run_id = validate_run_id(run_id)
        containers = await asyncio.to_thread(
            self._docker.list_containers,
            all_containers=True,
            label_filters=[f"{LABEL_MANAGED}=true", f"{LABEL_RUN_ID}={clean_run_id}"],
        )
        for attrs in containers:
            cid = attrs.get("Id")
            if isinstance(cid, str) and cid:
                await asyncio.to_thread(self._docker.remove_container, cid, force=True)

        for fallback_name in (
            sandbox_container_name_for_run(clean_run_id),
            checkout_container_name_for_run(clean_run_id),
            deps_installer_container_name_for_run(clean_run_id),
        ):
            await asyncio.to_thread(self._docker.remove_container, fallback_name, force=True)

        volumes = await asyncio.to_thread(
            self._docker.list_volumes,
            label_filters=[f"{LABEL_MANAGED}=true", f"{LABEL_RUN_ID}={clean_run_id}"],
        )
        for vol in volumes:
            vname = vol.get("Name")
            if isinstance(vname, str) and vname:
                await asyncio.to_thread(self._docker.remove_volume, vname, force=True)

        await asyncio.to_thread(
            self._docker.remove_volume,
            volume_name_for_run(clean_run_id),
            force=True,
        )
        await asyncio.to_thread(
            self._docker.remove_volume,
            deps_volume_name_for_run(clean_run_id),
            force=True,
        )

    async def _read_cgroup_oom_counters(self, container_id: str) -> tuple[int, int]:
        try:
            out: ExecOutput = await asyncio.to_thread(
                self._docker.exec_in_container,
                container_id,
                ["cat", "/sys/fs/cgroup/memory.events"],
                user=EXPECTED_SANDBOX_USER,
                workdir="/workspace",
            )
            if out.exit_code == 0:
                return _parse_cgroup_oom_counters(out.stdout.decode("utf-8", errors="replace"))
        except Exception:
            pass
        return 0, 0

    async def _raw_exec_for_selftest(
        self,
        run_id: str,
        cmd: list[str],
        *,
        timeout_seconds: float | None = None,
    ) -> RawExecResult:
        """Internal raw exec helper ONLY for `runner.selftest` (never exposed over HTTP)."""
        info = await self.get_sandbox(run_id)
        effective_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else self._settings.SANDBOX_COMMAND_TIMEOUT_SECONDS
        )
        before_oom_kill, before_oom = await self._read_cgroup_oom_counters(info.container_id)
        started = time.monotonic()

        try:
            exec_out: ExecOutput = await asyncio.wait_for(
                asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    cmd,
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                ),
                timeout=effective_timeout,
            )
        except TimeoutError:
            duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            await self.destroy_sandbox(info.run_id)
            return RawExecResult(
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {effective_timeout:.1f}s; sandbox destroyed.",
                duration_ms=duration_ms,
                oom_killed=False,
                timed_out=True,
            )

        duration_ms = round((time.monotonic() - started) * 1000.0, 2)

        oom_killed = False
        try:
            inspect_after = await asyncio.to_thread(
                self._docker.inspect_container, info.container_id
            )
            if bool((inspect_after.get("State") or {}).get("OOMKilled")):
                oom_killed = True
        except Exception:
            pass

        if not oom_killed:
            after_oom_kill, after_oom = await self._read_cgroup_oom_counters(info.container_id)
            if after_oom_kill > before_oom_kill or (
                after_oom > before_oom and exec_out.exit_code == 137
            ):
                oom_killed = True

        return RawExecResult(
            exit_code=exec_out.exit_code,
            stdout=exec_out.stdout.decode("utf-8", errors="replace"),
            stderr=exec_out.stderr.decode("utf-8", errors="replace"),
            duration_ms=duration_ms,
            oom_killed=oom_killed,
            timed_out=False,
        )

    async def get_workspace_size_bytes(self, container_id: str) -> int:
        """Measure total disk usage of /workspace inside the sandbox container."""
        out = await asyncio.to_thread(
            self._docker.exec_in_container,
            container_id,
            ["du", "-sb", "/workspace"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if out.exit_code != 0:
            return 0
        first_token = out.stdout.decode("utf-8", errors="replace").strip().split(maxsplit=1)
        if first_token and first_token[0].isdigit():
            return int(first_token[0])
        return 0

    async def enforce_workspace_size_limit(self, run_id: str, container_id: str) -> int:
        """Destroy sandbox and raise if /workspace exceeds SANDBOX_MAX_WORKSPACE_MB."""
        size_bytes = await self.get_workspace_size_bytes(container_id)
        max_bytes = self._settings.SANDBOX_MAX_WORKSPACE_MB * 1024 * 1024
        if size_bytes > max_bytes:
            await self.destroy_sandbox(run_id)
            raise SandboxWorkspaceLimitError(
                f"Workspace size ({size_bytes} bytes) exceeded "
                f"SANDBOX_MAX_WORKSPACE_MB={self._settings.SANDBOX_MAX_WORKSPACE_MB}; "
                "sandbox destroyed"
            )
        return size_bytes

    async def enforce_deps_size_limit(self, run_id: str, container_id: str) -> int:
        """Destroy sandbox and raise if /deps exceeds SANDBOX_DEPS_MAX_MB."""
        out = await asyncio.to_thread(
            self._docker.exec_in_container,
            container_id,
            ["du", "-sb", "/deps"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        size_bytes = 0
        if out.exit_code == 0:
            first_token = out.stdout.decode("utf-8", errors="replace").strip().split(maxsplit=1)
            if first_token and first_token[0].isdigit():
                size_bytes = int(first_token[0])
        max_bytes = self._settings.SANDBOX_DEPS_MAX_MB * 1024 * 1024
        if size_bytes > max_bytes:
            await self.destroy_sandbox(run_id)
            raise SandboxWorkspaceLimitError(
                f"Deps volume size ({size_bytes} bytes) exceeded "
                f"SANDBOX_DEPS_MAX_MB={self._settings.SANDBOX_DEPS_MAX_MB}; sandbox destroyed"
            )
        return size_bytes

    async def _run_in_container_tool(
        self,
        run_id: str,
        operation: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        info = await self.get_sandbox(run_id)
        encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            ["python", "-m", "repo_tools.sandbox_cli", operation],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
            stdin_data=encoded,
        )
        stdout_text = out.stdout.decode("utf-8", errors="replace").strip()
        stderr_text = out.stderr.decode("utf-8", errors="replace").strip()
        try:
            parsed = json.loads(stdout_text.splitlines()[-1]) if stdout_text else {}
        except ValueError as exc:
            raise SandboxToolError(
                f"In-container tool {operation!r} returned invalid JSON: {stderr_text[:200]}",
                http_status=500,
            ) from exc

        if not isinstance(parsed, dict):
            raise SandboxToolError(
                f"In-container tool {operation!r} returned unexpected payload",
                http_status=500,
            )

        if out.exit_code == 2 and operation == "apply-edits":
            result = parsed.get("result") or {}
            failures = result.get("failures") if isinstance(result, dict) else []
            raise SandboxEditError(
                "One or more edits failed validation or application; all changes reverted",
                failures=failures if isinstance(failures, list) else [],
            )

        if out.exit_code != 0 or not parsed.get("ok"):
            err_code = str(parsed.get("error_code") or "SANDBOX_TOOL_ERROR")
            err_msg = str(parsed.get("message") or stderr_text or f"{operation} failed")
            if err_code == "NOT_FOUND":
                status = 404
            elif err_code == "EXPORT_LIMIT_EXCEEDED":
                status = 413
            else:
                status = 422
            raise SandboxToolError(err_msg, error_code=err_code, http_status=status)

        result_obj = parsed.get("result")
        if not isinstance(result_obj, dict):
            raise SandboxToolError(f"Tool {operation!r} missing result object", http_status=500)
        return result_obj

    async def list_files(
        self,
        run_id: str,
        *,
        max_files: int = 500,
        max_file_bytes: int = 262_144,
    ) -> ListRepositoryFilesOutput:
        """List repository files inside the sandbox container using baked-in repo_tools."""
        result = await self._run_in_container_tool(
            run_id,
            "list-files",
            {
                "repo_path": "/workspace",
                "max_files": max_files,
                "max_file_bytes": max_file_bytes,
            },
        )
        return ListRepositoryFilesOutput.model_validate(result)

    async def read_file(
        self,
        run_id: str,
        *,
        relative_path: str,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = 200,
        max_bytes: int = 32_768,
    ) -> ReadFileOutput:
        """Read a bounded file slice inside the sandbox container using baked-in repo_tools."""
        result = await self._run_in_container_tool(
            run_id,
            "read-file",
            {
                "repo_path": "/workspace",
                "relative_path": relative_path,
                "start_line": start_line,
                "end_line": end_line,
                "max_lines": max_lines,
                "max_bytes": max_bytes,
            },
        )
        return ReadFileOutput.model_validate(result)

    async def search(
        self,
        run_id: str,
        *,
        query: str,
        fixed_strings: bool = True,
        case_sensitive: bool = False,
        glob: str | None = None,
        max_results: int = 50,
    ) -> SearchCodeOutput:
        """Search workspace code inside the sandbox container using baked-in repo_tools."""
        result = await self._run_in_container_tool(
            run_id,
            "search",
            {
                "repo_path": "/workspace",
                "query": query,
                "fixed_strings": fixed_strings,
                "case_sensitive": case_sensitive,
                "glob": glob,
                "max_results": max_results,
            },
        )
        return SearchCodeOutput.model_validate(result)

    async def apply_edits(
        self,
        run_id: str,
        request: ApplyEditsRequest,
    ) -> dict[str, Any]:
        """Apply all-or-nothing structured edits inside the container, then check workspace size."""
        info = await self.get_sandbox(run_id)
        payload = {
            "repo_path": "/workspace",
            "allowed_paths": request.allowed_paths,
            "edits": [e.model_dump(mode="json", exclude_none=True) for e in request.edits],
        }
        result = await self._run_in_container_tool(run_id, "apply-edits", payload)
        await self.enforce_workspace_size_limit(info.run_id, info.container_id)
        return result

    async def get_diff(self, run_id: str) -> DiffResponse:
        """Return git diff and numstat against base_sha (never raw git passthrough)."""
        info = await self.get_sandbox(run_id)
        git_prefix = [
            "git",
            "-C",
            "/workspace",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
        ]

        # Intent-to-add safe untracked files so newly created files appear in git diff.
        untracked_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "ls-files", "--others", "--exclude-standard", "-z"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if untracked_out.exit_code == 0 and untracked_out.stdout:
            safe_untracked = [
                p
                for p in untracked_out.stdout.decode("utf-8", errors="replace").split("\x00")
                if p and _is_safe_untracked_diff_path(p)
            ]
            if safe_untracked:
                await asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    [*git_prefix, "add", "-N", "--", *safe_untracked],
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                )

        numstat_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "diff", "--numstat", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if numstat_out.exit_code != 0:
            err = numstat_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git diff --numstat failed: {err}", http_status=500)

        files: list[DiffFileStat] = []
        total_ins = 0
        total_del = 0
        for line in numstat_out.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            ins_raw, del_raw, path = parts
            if is_sensitive_path(path):
                continue
            ins = int(ins_raw) if ins_raw.isdigit() else 0
            dels = int(del_raw) if del_raw.isdigit() else 0
            total_ins += ins
            total_del += dels
            files.append(DiffFileStat(path=path, insertions=ins, deletions=dels))

        diff_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "diff", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if diff_out.exit_code != 0:
            err = diff_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git diff failed: {err}", http_status=500)

        max_bytes = self._settings.SANDBOX_OUTPUT_MAX_KB * 1024
        diff_text, _, truncated = _truncate_output_streams(
            diff_out.stdout,
            b"",
            max_total_bytes=max_bytes,
        )

        return DiffResponse(
            base_sha=info.base_sha,
            branch_name=info.branch_name,
            files_changed=len(files),
            insertions=total_ins,
            deletions=total_del,
            files=files,
            diff_text=diff_text,
            truncated=truncated,
        )

    @staticmethod
    def _normalize_scope_paths(allowed_paths: list[str]) -> set[str]:
        normalized: set[str] = set()
        for raw in allowed_paths:
            stripped = raw.strip()
            if (
                not stripped
                or stripped.startswith(("/", "\\"))
                or "\\" in stripped
                or ".." in stripped.split("/")
            ):
                raise SandboxToolError(
                    f"Invalid allowed_path: {raw!r}",
                    error_code="SCOPE_VIOLATION",
                    http_status=422,
                )
            parts = [p for p in stripped.split("/") if p not in {"", "."}]
            if not parts:
                raise SandboxToolError(
                    f"Invalid allowed_path: {raw!r}",
                    error_code="SCOPE_VIOLATION",
                    http_status=422,
                )
            normalized.add("/".join(parts))
        return normalized

    async def export_changed_files(
        self,
        run_id: str,
        request: ExportChangedFilesRequest,
    ) -> ExportChangedFilesResponse:
        """Export changed files as base64 after enforcing scope, safety, and size caps."""
        info = await self.get_sandbox(run_id)
        allowed_set = self._normalize_scope_paths(request.allowed_paths)
        git_prefix = self._git_prefix()

        # Intent-to-add safe untracked files so newly created files appear in git diff --raw.
        untracked_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "ls-files", "--others", "--exclude-standard", "-z"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if untracked_out.exit_code == 0 and untracked_out.stdout:
            safe_untracked = [
                p
                for p in untracked_out.stdout.decode("utf-8", errors="replace").split("\x00")
                if p and _is_safe_untracked_diff_path(p)
            ]
            if safe_untracked:
                await asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    [*git_prefix, "add", "-N", "--", *safe_untracked],
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                )

        raw_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "diff", "--raw", "-z", "--no-renames", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if raw_out.exit_code != 0:
            err = raw_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git diff --raw failed: {err}", http_status=500)

        tokens = [
            tok for tok in raw_out.stdout.decode("utf-8", errors="replace").split("\x00") if tok
        ]
        if len(tokens) % 2 != 0:
            raise SandboxToolError("Malformed git diff --raw -z output", http_status=500)

        changed_paths: list[str] = []
        for idx in range(0, len(tokens), 2):
            header = tokens[idx]
            rel_path = tokens[idx + 1]
            if not header.startswith(":"):
                raise SandboxToolError("Malformed git diff --raw entry", http_status=500)
            fields = header[1:].split()
            if len(fields) != 5:
                raise SandboxToolError("Malformed git diff --raw metadata", http_status=500)
            old_mode, new_mode, _old_sha, _new_sha, status_flag = fields

            if old_mode == "120000" or new_mode == "120000":
                raise SandboxToolError(
                    f"Symlinks cannot be exported: {rel_path!r}",
                    error_code="EXPORT_SYMLINK_FORBIDDEN",
                    http_status=422,
                )
            if old_mode == "160000" or new_mode == "160000":
                raise SandboxToolError(
                    f"Submodule entries cannot be exported: {rel_path!r}",
                    error_code="EXPORT_UNSUPPORTED_CHANGE",
                    http_status=422,
                )
            if status_flag == "D":
                raise SandboxToolError(
                    f"Deleted files cannot be exported: {rel_path!r}",
                    error_code="EXPORT_DELETED_FORBIDDEN",
                    http_status=422,
                )
            if status_flag not in {"M", "A"}:
                raise SandboxToolError(
                    f"Unsupported git change status {status_flag!r} for {rel_path!r}",
                    error_code="EXPORT_UNSUPPORTED_CHANGE",
                    http_status=422,
                )
            if (status_flag == "M" and old_mode != new_mode) or new_mode != "100644":
                raise SandboxToolError(
                    f"File mode changes or non-100644 modes are forbidden: {rel_path!r}",
                    error_code="EXPORT_MODE_CHANGE_FORBIDDEN",
                    http_status=422,
                )
            if is_sensitive_path(rel_path):
                raise SandboxToolError(
                    f"Sensitive file cannot be exported: {rel_path!r}",
                    error_code="SECURITY_ERROR",
                    http_status=422,
                )
            if rel_path not in allowed_set:
                raise SandboxToolError(
                    f"Changed file {rel_path!r} is outside approved scope",
                    error_code="SCOPE_VIOLATION",
                    http_status=422,
                )
            changed_paths.append(rel_path)

        if len(changed_paths) > self._settings.SANDBOX_EXPORT_MAX_FILES:
            raise SandboxToolError(
                f"Changed files count ({len(changed_paths)}) exceeds cap "
                f"({self._settings.SANDBOX_EXPORT_MAX_FILES})",
                error_code="EXPORT_LIMIT_EXCEEDED",
                http_status=413,
            )

        numstat_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "diff", "--numstat", "-z", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if numstat_out.exit_code == 0 and numstat_out.stdout:
            for entry in numstat_out.stdout.decode("utf-8", errors="replace").split("\x00"):
                if not entry:
                    continue
                parts = entry.split("\t", 2)
                if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
                    raise SandboxToolError(
                        f"Binary diff detected for {parts[2]!r}",
                        error_code="BINARY_FILE_NOT_ALLOWED",
                        http_status=422,
                    )

        exported_items: list[ExportedFileEntry] = []
        total_bytes = 0
        if changed_paths:
            tool_out = await self._run_in_container_tool(
                run_id,
                "export-files",
                {
                    "repo_path": "/workspace",
                    "paths": changed_paths,
                    "allowed_paths": sorted(allowed_set),
                    "max_files": self._settings.SANDBOX_EXPORT_MAX_FILES,
                    "max_file_bytes": self._settings.SANDBOX_EXPORT_MAX_FILE_BYTES,
                    "max_total_bytes": self._settings.SANDBOX_EXPORT_MAX_TOTAL_BYTES,
                },
            )
            exported_items = [
                ExportedFileEntry.model_validate(item) for item in tool_out.get("files", [])
            ]
            total_bytes = int(tool_out.get("total_bytes") or 0)

        diff = await self.get_diff(run_id)
        diff_stats = [
            CodeDiffFileStat(
                path=f.path,
                insertions=f.insertions,
                deletions=f.deletions,
                status=f.status,
            )
            for f in diff.files
        ]
        diff_hash = compute_canonical_hash(
            {
                "base_sha": diff.base_sha,
                "branch_name": diff.branch_name,
                "files_changed": diff.files_changed,
                "insertions": diff.insertions,
                "deletions": diff.deletions,
                "files": [s.model_dump(mode="json") for s in diff_stats],
                "diff_text": diff.diff_text,
                "truncated": diff.truncated,
            }
        )

        return ExportChangedFilesResponse(
            base_sha=diff.base_sha,
            branch_name=diff.branch_name,
            diff_hash=diff_hash,
            total_bytes=total_bytes,
            files=exported_items,
        )

    async def exec_command(
        self,
        run_id: str,
        *,
        command: str,
        timeout_seconds: float | None = None,
    ) -> ExecResponse:
        """Execute an allowlisted command as an argument array with timeout, caps, and watchdog."""
        try:
            validation = ensure_allowed_command(command)
        except CommandPolicyError as exc:
            raise SandboxCommandPolicyError(str(exc)) from exc

        info = await self.get_sandbox(run_id)
        effective_timeout = (
            min(timeout_seconds, self._settings.SANDBOX_COMMAND_TIMEOUT_SECONDS)
            if timeout_seconds is not None
            else self._settings.SANDBOX_COMMAND_TIMEOUT_SECONDS
        )
        before_oom_kill, before_oom = await self._read_cgroup_oom_counters(info.container_id)
        started = time.monotonic()

        try:
            exec_out: ExecOutput = await asyncio.wait_for(
                asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    list(validation.argv),
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                ),
                timeout=effective_timeout,
            )
        except TimeoutError:
            duration_ms = round((time.monotonic() - started) * 1000.0, 2)
            # Force-removing the container kills the entire container PID namespace / process group.
            await self.destroy_sandbox(info.run_id)
            return ExecResponse(
                command=command,
                argv=list(validation.argv),
                exit_code=124,
                stdout="",
                stderr=(
                    f"Command timed out after {effective_timeout:.1f}s; "
                    "process group killed and sandbox destroyed."
                ),
                duration_ms=duration_ms,
                oom_killed=False,
                timed_out=True,
                sandbox_destroyed=True,
                truncated=False,
                resource_usage=ResourceUsageSnapshot(),
            )

        duration_ms = round((time.monotonic() - started) * 1000.0, 2)

        oom_killed = False
        try:
            inspect_after = await asyncio.to_thread(
                self._docker.inspect_container, info.container_id
            )
            if bool((inspect_after.get("State") or {}).get("OOMKilled")):
                oom_killed = True
        except Exception:
            pass

        if not oom_killed:
            after_oom_kill, after_oom = await self._read_cgroup_oom_counters(info.container_id)
            if after_oom_kill > before_oom_kill or (
                after_oom > before_oom and exec_out.exit_code == 137
            ):
                oom_killed = True

        resource_usage = ResourceUsageSnapshot()
        try:
            raw_stats = await asyncio.to_thread(self._docker.container_stats, info.container_id)
            resource_usage = _extract_resource_usage(raw_stats)
        except Exception:
            pass

        await self.enforce_workspace_size_limit(info.run_id, info.container_id)

        stdout_text, stderr_text, truncated = _truncate_output_streams(
            exec_out.stdout,
            exec_out.stderr,
            max_total_bytes=self._settings.SANDBOX_OUTPUT_MAX_KB * 1024,
        )

        return ExecResponse(
            command=command,
            argv=list(validation.argv),
            exit_code=exec_out.exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_ms=duration_ms,
            oom_killed=oom_killed,
            timed_out=False,
            sandbox_destroyed=False,
            truncated=truncated,
            resource_usage=resource_usage,
        )

    def _git_prefix(self) -> list[str]:
        return [
            "git",
            "-C",
            "/workspace",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
        ]

    async def _compute_workspace_diff_hash(self, info: SandboxInfo) -> str:
        """Compute deterministic SHA-256 hash of `git diff <base_sha>` in /workspace."""
        git_prefix = self._git_prefix()
        untracked_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "ls-files", "--others", "--exclude-standard", "-z"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if untracked_out.exit_code == 0 and untracked_out.stdout:
            safe_untracked = [
                p
                for p in untracked_out.stdout.decode("utf-8", errors="replace").split("\x00")
                if p and _is_safe_untracked_diff_path(p)
            ]
            if safe_untracked:
                await asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    [*git_prefix, "add", "-N", "--", *safe_untracked],
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                )

        diff_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "diff", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if diff_out.exit_code != 0:
            err = diff_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git diff failed: {err}", http_status=500)
        return hashlib.sha256(diff_out.stdout).hexdigest()

    async def _stash_workspace_for_baseline(self, info: SandboxInfo) -> bool:
        """Stash any modified/untracked changes so baseline runs on unmodified base_sha."""
        git_prefix = self._git_prefix()
        # Unstage any intent-to-add (`git add -N`) entries from diff hashing before stashing.
        await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "reset", "-q"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        status_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "status", "--porcelain"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if status_out.exit_code != 0:
            err = status_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git status failed before baseline: {err}", http_status=500)
        if not status_out.stdout.strip():
            return False

        stash_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [
                *git_prefix,
                "-c",
                "user.name=sandbox",
                "-c",
                "user.email=sandbox@localhost",
                "stash",
                "push",
                "--include-untracked",
                "-m",
                "agentic-baseline",
            ],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if stash_out.exit_code != 0:
            err = stash_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git stash failed before baseline: {err}", http_status=500)
        return True

    async def _restore_workspace_after_baseline(
        self,
        info: SandboxInfo,
        *,
        stashed: bool,
    ) -> None:
        """Clean any baseline artifacts and restore stashed modifications."""
        git_prefix = self._git_prefix()
        reset_out = await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "reset", "--hard", info.base_sha],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )
        if reset_out.exit_code != 0:
            err = reset_out.stderr.decode("utf-8", errors="replace").strip()
            raise SandboxToolError(f"git reset failed after baseline: {err}", http_status=500)

        await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            [*git_prefix, "clean", "-fd"],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )

        if stashed:
            pop_out = await asyncio.to_thread(
                self._docker.exec_in_container,
                info.container_id,
                [*git_prefix, "stash", "pop"],
                user=EXPECTED_SANDBOX_USER,
                workdir="/workspace",
            )
            if pop_out.exit_code != 0:
                err = pop_out.stderr.decode("utf-8", errors="replace").strip()
                raise SandboxToolError(
                    f"git stash pop failed after baseline: {err}",
                    http_status=500,
                )

    async def _exec_pytest_in_container(
        self,
        info: SandboxInfo,
        *,
        argv: list[str],
        display_cmd: str,
        timeout_seconds: float,
    ) -> RunTestsResponse:
        # Remove any stale JUnit XML from a previous test run before executing.
        await asyncio.to_thread(
            self._docker.exec_in_container,
            info.container_id,
            ["rm", "-f", JUNIT_XML_FIXED_PATH],
            user=EXPECTED_SANDBOX_USER,
            workdir="/workspace",
        )

        before_oom_kill, before_oom = await self._read_cgroup_oom_counters(info.container_id)
        started = time.monotonic()

        try:
            exec_out: ExecOutput = await asyncio.wait_for(
                asyncio.to_thread(
                    self._docker.exec_in_container,
                    info.container_id,
                    argv,
                    user=EXPECTED_SANDBOX_USER,
                    workdir="/workspace",
                ),
                timeout=timeout_seconds,
            )
        except TimeoutError:
            duration_s = round(time.monotonic() - started, 3)
            await self.destroy_sandbox(info.run_id)
            return RunTestsResponse(
                command=display_cmd,
                argv=argv,
                exit_code=124,
                duration_s=duration_s,
                oom_killed=False,
                timed_out=True,
                sandbox_destroyed=True,
                output_truncated=False,
                stdout="",
                stderr=(
                    f"Test run timed out after {timeout_seconds:.1f}s; "
                    "process group killed and sandbox destroyed."
                ),
            )

        duration_s = round(time.monotonic() - started, 3)

        oom_killed = False
        try:
            inspect_after = await asyncio.to_thread(
                self._docker.inspect_container, info.container_id
            )
            if bool((inspect_after.get("State") or {}).get("OOMKilled")):
                oom_killed = True
        except Exception:
            pass

        if not oom_killed:
            after_oom_kill, after_oom = await self._read_cgroup_oom_counters(info.container_id)
            if after_oom_kill > before_oom_kill or (
                after_oom > before_oom and exec_out.exit_code == 137
            ):
                oom_killed = True

        resource_usage = ResourceUsageSnapshot()
        try:
            raw_stats = await asyncio.to_thread(self._docker.container_stats, info.container_id)
            resource_usage = _extract_resource_usage(raw_stats)
        except Exception:
            pass

        await self.enforce_workspace_size_limit(info.run_id, info.container_id)

        stdout_text, stderr_text, output_truncated = _truncate_output_streams(
            exec_out.stdout,
            exec_out.stderr,
            max_total_bytes=self._settings.SANDBOX_OUTPUT_MAX_KB * 1024,
        )

        # Read JUnit XML ONLY from the single fixed tmpfs path.
        xml_parsed = False
        counts: TestCounts | None = None
        failures: list[TestFailure] = []
        truncated_failures_count = 0
        try:
            xml_out = await asyncio.to_thread(
                self._docker.exec_in_container,
                info.container_id,
                ["cat", JUNIT_XML_FIXED_PATH],
                user=EXPECTED_SANDBOX_USER,
                workdir="/workspace",
            )
            if xml_out.exit_code == 0 and xml_out.stdout.strip():
                raw_xml = xml_out.stdout[: 2 * 1024 * 1024].decode("utf-8", errors="replace")
                counts, failures, truncated_failures_count = parse_junit_xml(raw_xml)
                xml_parsed = True
        except Exception:
            xml_parsed = False
        finally:
            await asyncio.to_thread(
                self._docker.exec_in_container,
                info.container_id,
                ["rm", "-f", JUNIT_XML_FIXED_PATH],
                user=EXPECTED_SANDBOX_USER,
                workdir="/workspace",
            )

        if not xml_parsed or counts is None:
            full_stdout = exec_out.stdout.decode("utf-8", errors="replace")
            full_stderr = exec_out.stderr.decode("utf-8", errors="replace")
            counts, failures, truncated_failures_count = parse_pytest_text_fallback(
                full_stdout, full_stderr
            )

        return RunTestsResponse(
            command=display_cmd,
            argv=argv,
            exit_code=exec_out.exit_code,
            duration_s=duration_s,
            oom_killed=oom_killed,
            timed_out=False,
            sandbox_destroyed=False,
            output_truncated=output_truncated,
            stdout=stdout_text,
            stderr=stderr_text,
            resource_usage=resource_usage,
            counts=counts,
            failures=failures,
            truncated_failures_count=truncated_failures_count,
            xml_parsed=xml_parsed,
        )

    async def run_tests(self, run_id: str, request: RunTestsRequest) -> RunTestsResponse:
        """Execute pytest from fixed templates with JUnit XML & optional baseline restore."""
        argv, display_cmd = build_pytest_argv(
            scope=request.scope,
            mode=request.mode,
            test_ids=request.test_ids,
        )
        info = await self.get_sandbox(run_id)
        timeout_seconds = (
            self._settings.TEST_BROAD_TIMEOUT_SECONDS
            if request.mode == "broad"
            else self._settings.TEST_RELEVANT_TIMEOUT_SECONDS
        )

        if not request.baseline:
            return await self._exec_pytest_in_container(
                info,
                argv=argv,
                display_cmd=display_cmd,
                timeout_seconds=timeout_seconds,
            )

        diff_hash_before = await self._compute_workspace_diff_hash(info)
        stashed = await self._stash_workspace_for_baseline(info)
        response: RunTestsResponse | None = None
        restore_error: Exception | None = None

        try:
            response = await self._exec_pytest_in_container(
                info,
                argv=argv,
                display_cmd=display_cmd,
                timeout_seconds=timeout_seconds,
            )
        finally:
            sandbox_destroyed = response is not None and response.sandbox_destroyed
            if not sandbox_destroyed:
                try:
                    await self._restore_workspace_after_baseline(info, stashed=stashed)
                    diff_hash_after = await self._compute_workspace_diff_hash(info)
                    if diff_hash_after != diff_hash_before:
                        restore_error = SandboxStateMismatchError(
                            "Baseline restore altered workspace diff hash: "
                            f"before={diff_hash_before}, after={diff_hash_after}"
                        )
                    elif response is not None:
                        response = response.model_copy(
                            update={
                                "diff_hash_before": diff_hash_before,
                                "diff_hash_after": diff_hash_after,
                            }
                        )
                except Exception as exc:
                    if restore_error is None:
                        restore_error = exc

        if restore_error is not None:
            raise restore_error

        assert response is not None
        return response
