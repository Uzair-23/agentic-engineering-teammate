from __future__ import annotations

import copy
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from github_client import GitHubRepository

from checkout.oneshot import perform_oneshot_checkout
from runner.config import SandboxManagerSettings
from runner.docker_adapter import ContainerSpec, ExecOutput
from runner.exceptions import (
    SandboxCheckoutError,
    SandboxConcurrencyLimitError,
    SandboxPolicyViolationError,
)
from runner.manager import SandboxManager, derive_branch_name
from runner.policy_audit import (
    LABEL_CREATED_AT,
    LABEL_MANAGED,
    LABEL_RUN_ID,
    audit_container_policy,
)
from runner.reaper import reap_expired_and_orphan_sandboxes_sync


class FakeDockerBackend:
    """In-memory mock Docker backend for deterministic Stage A unit tests."""

    def __init__(self, *, checkout_exit_code: int = 0) -> None:
        self.volumes: dict[str, dict[str, Any]] = {}
        self.containers: dict[str, dict[str, Any]] = {}
        self.exec_calls: list[tuple[str, list[str]]] = []
        self.checkout_exit_code = checkout_exit_code
        self.seq = 0
        self.mutate_next_sandbox_attrs: dict[str, Any] | None = None

    def ping(self) -> bool:
        return True

    def create_volume(self, name: str, *, labels: dict[str, str]) -> dict[str, Any]:
        vol = {"Name": name, "Labels": dict(labels), "CreatedAt": datetime.now(UTC).isoformat()}
        self.volumes[name] = vol
        return vol

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        self.volumes.pop(name, None)

    def list_volumes(self, *, label_filters: list[str] | None = None) -> list[dict[str, Any]]:
        return [
            v for v in self.volumes.values() if _match_labels(v.get("Labels") or {}, label_filters)
        ]

    def create_and_start_container(self, spec: ContainerSpec) -> str:
        self.seq += 1
        cid = f"cid-{self.seq}-{spec.name}"
        mounts = [
            {
                "Type": m.get("type", "volume"),
                "Name": m["source"],
                "Source": f"/var/lib/docker/volumes/{m['source']}/_data",
                "Destination": m["target"],
                "RW": not bool(m.get("read_only", False)),
            }
            for m in spec.mounts
        ]
        attrs: dict[str, Any] = {
            "Id": cid,
            "Name": f"/{spec.name}",
            "Created": datetime.now(UTC).isoformat(),
            "State": {"Status": "running", "OOMKilled": False},
            "Config": {
                "Image": spec.image,
                "User": spec.user,
                "Env": [f"{k}={v}" for k, v in spec.environment.items()],
                "Labels": dict(spec.labels),
            },
            "HostConfig": {
                "Privileged": spec.privileged,
                "NetworkMode": spec.network_mode,
                "CapDrop": list(spec.cap_drop),
                "CapAdd": None,
                "SecurityOpt": list(spec.security_opt),
                "ReadonlyRootfs": spec.read_only,
                "Devices": [],
                "Binds": None,
                "Init": spec.init,
                "Memory": spec.mem_limit_bytes,
                "MemorySwap": spec.memswap_limit_bytes,
                "NanoCpus": spec.nano_cpus,
                "PidsLimit": spec.pids_limit,
                "Ulimits": [
                    {"Name": str(u["name"]), "Soft": int(u["soft"]), "Hard": int(u["hard"])}
                    for u in spec.ulimits
                ],
                "Tmpfs": dict(spec.tmpfs),
            },
            "Mounts": mounts,
        }
        if spec.labels.get("agentic.kind") == "sandbox" and self.mutate_next_sandbox_attrs:
            for key, val in self.mutate_next_sandbox_attrs.items():
                if isinstance(val, dict) and isinstance(attrs.get(key), dict):
                    attrs[key].update(val)
                else:
                    attrs[key] = val
            self.mutate_next_sandbox_attrs = None
        self.containers[cid] = attrs
        return cid

    def wait_container(self, container_id: str, *, timeout_seconds: float) -> int:
        _ = (container_id, timeout_seconds)
        return self.checkout_exit_code

    def get_container_logs(
        self, container_id: str, *, stdout: bool = True, stderr: bool = True
    ) -> tuple[bytes, bytes]:
        _ = (container_id, stdout, stderr)
        if self.checkout_exit_code != 0:
            return b"", b"checkout failed"
        return b'{"commit_sha": "' + b"a" * 40 + b'", "file_count": 3, "size_bytes": 120}\n', b""

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.containers[container_id])

    def remove_container(self, container_id: str, *, force: bool = True) -> None:
        _ = force
        if container_id in self.containers:
            self.containers.pop(container_id, None)
            return
        for cid, attrs in list(self.containers.items()):
            if attrs.get("Name") == f"/{container_id}":
                self.containers.pop(cid, None)

    def list_containers(
        self, *, all_containers: bool = True, label_filters: list[str] | None = None
    ) -> list[dict[str, Any]]:
        _ = all_containers
        return [
            copy.deepcopy(c)
            for c in self.containers.values()
            if _match_labels((c.get("Config") or {}).get("Labels") or {}, label_filters)
        ]

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput:
        _ = (user, workdir, stdin_data)
        self.exec_calls.append((container_id, cmd))
        return ExecOutput(exit_code=0, stdout=b"", stderr=b"")

    def container_stats(self, container_id: str) -> dict[str, Any]:
        _ = container_id
        return {}


def _match_labels(labels: dict[str, Any], label_filters: list[str] | None) -> bool:
    if not label_filters:
        return True
    for item in label_filters:
        if "=" in item:
            k, v = item.split("=", 1)
            if str(labels.get(k)) != v:
                return False
        elif item not in labels:
            return False
    return True


class FakeGitHubClient:
    def __init__(self, *, size_kb: int = 100) -> None:
        self.size_kb = size_kb
        self.scoped_calls: list[tuple[int, str, dict[str, str] | None]] = []

    async def get_repository(self, installation_id: int, owner: str, repo: str) -> GitHubRepository:
        _ = installation_id
        return GitHubRepository(
            id=1,
            owner=owner,
            name=repo,
            full_name=f"{owner}/{repo}",
            default_branch="main",
            language="Python",
            size_kb=self.size_kb,
        )

    async def get_scoped_installation_token(
        self,
        installation_id: int,
        *,
        repository: str,
        permissions: dict[str, str] | None = None,
    ) -> str:
        self.scoped_calls.append((installation_id, repository, permissions))
        return "ghs_scoped_read_secret_token"


def _valid_attrs(*, run_id: str = "run-1", volume: str = "agentic-ws-run-1") -> dict[str, Any]:
    return {
        "Config": {
            "Image": "agentic-sandbox-python:local",
            "User": "10001:10001",
            "Env": ["PATH=/opt/sandbox-venv/bin:/usr/bin", "HOME=/tmp"],
            "Labels": {
                LABEL_MANAGED: "true",
                LABEL_RUN_ID: run_id,
                LABEL_CREATED_AT: datetime.now(UTC).isoformat(),
            },
        },
        "HostConfig": {
            "Privileged": False,
            "NetworkMode": "none",
            "CapDrop": ["ALL"],
            "CapAdd": None,
            "SecurityOpt": ["no-new-privileges:true"],
            "ReadonlyRootfs": True,
            "Devices": [],
            "Binds": None,
            "Init": True,
            "Memory": 1024 * 1024 * 1024,
            "MemorySwap": 1024 * 1024 * 1024,
            "NanoCpus": 1_000_000_000,
            "PidsLimit": 128,
            "Ulimits": [
                {"Name": "nofile", "Soft": 256, "Hard": 256},
                {"Name": "nproc", "Soft": 128, "Hard": 128},
                {"Name": "fsize", "Soft": 33554432, "Hard": 33554432},
            ],
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"},
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": volume,
                "Source": f"/var/lib/docker/volumes/{volume}/_data",
                "Destination": "/workspace",
                "RW": True,
            }
        ],
    }


def test_policy_audit_accepts_compliant_container_and_rejects_violations() -> None:
    base = _valid_attrs()
    assert (
        audit_container_policy(
            base, expected_volume_name="agentic-ws-run-1", expected_run_id="run-1"
        )
        == []
    )

    mutations: list[tuple[str, Any]] = [
        ("privileged", lambda d: d["HostConfig"].__setitem__("Privileged", True)),
        ("network", lambda d: d["HostConfig"].__setitem__("NetworkMode", "bridge")),
        ("cap_drop", lambda d: d["HostConfig"].__setitem__("CapDrop", [])),
        ("writable_rootfs", lambda d: d["HostConfig"].__setitem__("ReadonlyRootfs", False)),
        ("root_user", lambda d: d["Config"].__setitem__("User", "0:0")),
        ("swap_enabled", lambda d: d["HostConfig"].__setitem__("MemorySwap", 2 * 1024**3)),
        ("missing_pids", lambda d: d["HostConfig"].__setitem__("PidsLimit", 0)),
        (
            "docker_sock_mount",
            lambda d: d["Mounts"].append(
                {
                    "Type": "bind",
                    "Name": "",
                    "Source": "/var/run/docker.sock",
                    "Destination": "/var/run/docker.sock",
                    "RW": True,
                }
            ),
        ),
        ("secret_env", lambda d: d["Config"]["Env"].append("GROQ_API_KEY=secret")),
        (
            "seccomp_unconfined",
            lambda d: d["HostConfig"]["SecurityOpt"].append("seccomp=unconfined"),
        ),
    ]
    for _label, mutator in mutations:
        mutated = copy.deepcopy(base)
        mutator(mutated)
        with pytest.raises(SandboxPolicyViolationError):
            audit_container_policy(
                mutated,
                expected_volume_name="agentic-ws-run-1",
                expected_run_id="run-1",
            )


@pytest.mark.asyncio
async def test_lifecycle_create_branch_audit_concurrency_and_destroy() -> None:
    backend = FakeDockerBackend()
    gh = FakeGitHubClient(size_kb=512)
    settings = SandboxManagerSettings(SANDBOX_MAX_CONCURRENT=1)
    manager = SandboxManager(settings, backend, gh)
    base_sha = "a" * 40

    info = await manager.create_sandbox(
        run_id="run-11112222",
        task_id="task-99998888",
        installation_id=7,
        owner="acme",
        name="widget",
        base_sha=base_sha,
    )
    assert info.branch_name == derive_branch_name("task-99998888", "run-11112222")
    assert gh.scoped_calls == [(7, "widget", {"contents": "read"})]
    # Checkout container was removed; only the sandbox container remains.
    assert len(backend.containers) == 1
    assert len(backend.volumes) == 1
    assert any(
        cmd[:6] == ["git", "-C", "/workspace", "-c", "core.hooksPath=/dev/null", "-c"]
        and "checkout" in cmd
        for _, cmd in backend.exec_calls
    )

    # Concurrency limit enforced -> 429 error class
    with pytest.raises(SandboxConcurrencyLimitError):
        await manager.create_sandbox(
            run_id="run-33334444",
            task_id="task-1234",
            installation_id=7,
            owner="acme",
            name="widget",
            base_sha=base_sha,
        )

    await manager.destroy_sandbox("run-11112222")
    # Idempotent second call
    await manager.destroy_sandbox("run-11112222")
    assert len(backend.containers) == 0
    assert len(backend.volumes) == 0


@pytest.mark.asyncio
async def test_policy_violation_aborts_before_first_exec_and_cleans_up() -> None:
    backend = FakeDockerBackend()
    backend.mutate_next_sandbox_attrs = {"HostConfig": {"NetworkMode": "bridge"}}
    gh = FakeGitHubClient(size_kb=100)
    settings = SandboxManagerSettings(SANDBOX_MAX_CONCURRENT=2)
    manager = SandboxManager(settings, backend, gh)

    with pytest.raises(SandboxPolicyViolationError):
        await manager.create_sandbox(
            run_id="run-bad-policy",
            task_id="task-1",
            installation_id=7,
            owner="acme",
            name="widget",
            base_sha="b" * 40,
        )

    assert backend.exec_calls == []
    assert len(backend.containers) == 0
    assert len(backend.volumes) == 0


@pytest.mark.asyncio
async def test_oversized_repo_rejected_before_volume_creation() -> None:
    backend = FakeDockerBackend()
    gh = FakeGitHubClient(size_kb=60 * 1024)
    settings = SandboxManagerSettings(REPO_MAX_SIZE_MB=50)
    manager = SandboxManager(settings, backend, gh)

    with pytest.raises(SandboxCheckoutError):
        await manager.create_sandbox(
            run_id="run-big",
            task_id="task-1",
            installation_id=7,
            owner="acme",
            name="widget",
            base_sha="c" * 40,
        )
    assert gh.scoped_calls == []
    assert backend.volumes == {}


def test_reaper_cleans_expired_containers_and_orphan_volumes() -> None:
    backend = FakeDockerBackend()
    old_ts = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    fresh_ts = datetime.now(UTC).isoformat()

    backend.create_volume(
        "agentic-ws-old",
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: "old", LABEL_CREATED_AT: old_ts},
    )
    backend.create_volume(
        "agentic-ws-orphan",
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: "orphan", LABEL_CREATED_AT: fresh_ts},
    )
    backend.create_volume(
        "agentic-ws-fresh",
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: "fresh", LABEL_CREATED_AT: fresh_ts},
    )

    for run_id, ts in (("old", old_ts), ("fresh", fresh_ts)):
        backend.containers[f"c-{run_id}"] = {
            "Id": f"c-{run_id}",
            "Created": ts,
            "Config": {
                "Labels": {
                    LABEL_MANAGED: "true",
                    "agentic.kind": "sandbox",
                    LABEL_RUN_ID: run_id,
                    LABEL_CREATED_AT: ts,
                }
            },
        }

    report = reap_expired_and_orphan_sandboxes_sync(
        backend, max_lifetime_minutes=20, clean_all_orphans=True
    )
    assert "c-old" in report.removed_containers
    assert "agentic-ws-old" in report.removed_volumes
    assert "agentic-ws-orphan" in report.removed_volumes
    assert "c-fresh" in backend.containers
    assert "agentic-ws-fresh" in backend.volumes


def test_oneshot_checkout_fetches_exact_base_sha_without_token_leak(tmp_path: Path) -> None:
    work = tmp_path / "seed"
    bare = tmp_path / "remote.git"
    ws = tmp_path / "ws"
    work.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def g(args: list[str], cwd: Path | None = None) -> str:
        p = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd,
            env=git_env,
            capture_output=True,
            text=True,
            check=True,
        )
        return p.stdout.strip()

    g(["init", "-b", "main"], cwd=work)
    (work / "app.py").write_text("x = 1\n", encoding="utf-8")
    g(["add", "."], cwd=work)
    g(["commit", "-m", "c1"], cwd=work)
    first_sha = g(["rev-parse", "HEAD"], cwd=work)

    (work / "app.py").write_text("x = 2\n", encoding="utf-8")
    g(["add", "."], cwd=work)
    g(["commit", "-m", "c2"], cwd=work)
    g(["clone", "--bare", str(work), str(bare)])
    g(["config", "uploadpack.allowReachableSHA1InWant", "true"], cwd=bare)

    token = "ghs_oneshot_secret_token"
    report = perform_oneshot_checkout(
        owner="acme",
        name="widget",
        base_sha=first_sha,
        workspace=ws,
        max_files=100,
        max_size_mb=10,
        timeout_seconds=30.0,
        token=token,
        remote_url_override=bare.as_uri(),
        allow_file_protocol=True,
    )
    assert report["commit_sha"] == first_sha
    assert (ws / "app.py").read_text(encoding="utf-8") == "x = 1\n"
    cfg = (ws / ".git" / "config").read_text(encoding="utf-8")
    assert token not in cfg
    assert "x-access-token" not in cfg
