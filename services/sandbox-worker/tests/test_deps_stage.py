from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from github_client import GitHubRepository
from pydantic import SecretStr

from runner.config import SandboxManagerSettings
from runner.deps_parser import parse_requirements_from_files
from runner.docker_adapter import ContainerSpec, ExecOutput
from runner.manager import (
    SandboxManager,
    deps_volume_name_for_run,
    volume_name_for_run,
)
from runner.policy_audit import (
    EXPECTED_SANDBOX_USER,
    LABEL_CREATED_AT,
    LABEL_MANAGED,
    LABEL_RUN_ID,
    audit_container_policy,
)
from runner.reaper import reap_expired_and_orphan_sandboxes_sync


def test_parse_requirements_static_only_no_code_execution() -> None:
    files = {
        "pyproject.toml": (
            '[project]\nname = "demo"\nversion = "0.1.0"\n'
            'dependencies = ["httpx>=0.27.0", "pydantic==2.9.0"]\n'
            "[project.optional-dependencies]\n"
            'test = ["pytest-asyncio>=0.24"]\n'
            'docs = ["mkdocs>=1.6"]\n'
        ),
        "requirements.txt": (
            "# comment\n"
            "requests>=2.31.0  # inline\n"
            "-e .\n"
            "--extra-index-url https://evil.example/simple\n"
            "git+https://github.com/evil/repo.git\n"
            "../local_pkg\n"
        ),
        "requirements-dev.txt": "ruff>=0.8.0\n",
        "setup.py": "raise RuntimeError('setup.py must never be executed!')\n",
    }
    parsed = parse_requirements_from_files(files)
    assert parsed == [
        "httpx>=0.27.0",
        "pydantic==2.9.0",
        "pytest-asyncio>=0.24",
        "ruff>=0.8.0",
        "requests>=2.31.0",
    ]


def test_egress_proxy_allowlist_connect_only() -> None:
    proxy_path = Path(__file__).resolve().parents[3] / "infra" / "egress_proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("egress_proxy_mod", proxy_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.is_allowed_connect_target("pypi.org:443") == ("pypi.org", 443)
    assert mod.is_allowed_connect_target("files.pythonhosted.org:443") == (
        "files.pythonhosted.org",
        443,
    )
    assert mod.is_allowed_connect_target("pypi.org:80") is None
    assert mod.is_allowed_connect_target("example.com:443") is None
    assert mod.is_allowed_connect_target("169.254.169.254:80") is None
    assert mod.is_allowed_connect_target("169.254.169.254:443") is None
    assert mod.is_allowed_connect_target("github.com:443") is None


class _FakeGitHub:
    async def get_repository(self, installation_id: int, owner: str, repo: str) -> GitHubRepository:
        return GitHubRepository(
            id=1,
            name=repo,
            full_name=f"{owner}/{repo}",
            owner=owner,
            private=True,
            default_branch="main",
            size_kb=100,
        )

    async def get_scoped_installation_token(
        self,
        installation_id: int,
        *,
        repository: str,
        permissions: dict[str, str] | None = None,
    ) -> str:
        return "ghs_test_token_123456"


class _FakeDepsDockerBackend:
    def __init__(self) -> None:
        self.volumes: dict[str, dict[str, Any]] = {}
        self.containers: dict[str, dict[str, Any]] = {}
        self.created_specs: list[ContainerSpec] = []
        self.seq = 0

    def ping(self) -> bool:
        return True

    def create_volume(self, name: str, *, labels: dict[str, str]) -> dict[str, Any]:
        vol = {"Name": name, "Labels": dict(labels), "CreatedAt": datetime.now(UTC).isoformat()}
        self.volumes[name] = vol
        return vol

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        self.volumes.pop(name, None)

    def list_volumes(self, *, label_filters: list[str] | None = None) -> list[dict[str, Any]]:
        res = []
        for vol in self.volumes.values():
            labels = vol.get("Labels") or {}
            if not label_filters or all(
                labels.get(f.split("=", 1)[0]) == f.split("=", 1)[1] for f in label_filters
            ):
                res.append(vol)
        return res

    def create_and_start_container(self, spec: ContainerSpec) -> str:
        self.seq += 1
        self.created_specs.append(spec)
        cid = f"cid-{self.seq}-{spec.name}"
        mounts = [
            {
                "Type": m["type"],
                "Name": m["source"],
                "Source": m["source"],
                "Destination": m["target"],
                "RW": not bool(m.get("read_only", False)),
            }
            for m in spec.mounts
        ]
        self.containers[cid] = {
            "Id": cid,
            "Config": {
                "Image": spec.image,
                "User": spec.user,
                "Labels": dict(spec.labels),
                "Env": [f"{k}={v}" for k, v in spec.environment.items()],
            },
            "HostConfig": {
                "Privileged": spec.privileged,
                "NetworkMode": spec.network_mode,
                "CapDrop": list(spec.cap_drop),
                "CapAdd": [],
                "SecurityOpt": list(spec.security_opt),
                "ReadonlyRootfs": spec.read_only,
                "Devices": [],
                "Binds": [],
                "Init": spec.init,
                "Memory": spec.mem_limit_bytes,
                "MemorySwap": spec.memswap_limit_bytes,
                "NanoCpus": spec.nano_cpus,
                "PidsLimit": spec.pids_limit,
                "Ulimits": [
                    {"Name": u["name"], "Soft": u["soft"], "Hard": u["hard"]} for u in spec.ulimits
                ],
                "Tmpfs": dict(spec.tmpfs),
            },
            "Mounts": mounts,
            "State": {"Status": "running", "OOMKilled": False},
        }
        return cid

    def wait_container(self, container_id: str, *, timeout_seconds: float) -> int:
        return 0

    def get_container_logs(
        self, container_id: str, *, stdout: bool = True, stderr: bool = True
    ) -> tuple[bytes, bytes]:
        attrs = self.containers[container_id]
        kind = attrs["Config"]["Labels"].get("agentic.kind")
        if kind == "deps-inspect":
            return (
                b'{"files":{"pyproject.toml":"[project]\\n'
                b'name=\\"x\\"\\nversion=\\"0.1.0\\"\\n'
                b'dependencies=[\\"httpx>=0.27\\"]\\n"},"has_src":true}\n',
                b"",
            )
        return b'{"commit_sha":"' + b"a" * 40 + b'"}\n', b""

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        return self.containers[container_id]

    def remove_container(self, container_id: str, *, force: bool = True) -> None:
        self.containers.pop(container_id, None)

    def list_containers(
        self, *, all_containers: bool = True, label_filters: list[str] | None = None
    ) -> list[dict[str, Any]]:
        res = []
        for c in self.containers.values():
            labels = c["Config"]["Labels"]
            if not label_filters or all(
                labels.get(f.split("=", 1)[0]) == f.split("=", 1)[1] for f in label_filters
            ):
                res.append(c)
        return res

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput:
        if cmd == ["du", "-sb", "/deps"]:
            return ExecOutput(0, b"1048576\t/deps\n", b"")
        return ExecOutput(0, b"", b"")

    def container_stats(self, container_id: str) -> dict[str, Any]:
        return {}


@pytest.mark.asyncio
async def test_stage_b_deps_installer_mounts_ro_sets_pythonpath_and_cleans_up() -> None:
    backend = _FakeDepsDockerBackend()
    settings = SandboxManagerSettings(
        SANDBOX_API_TOKEN=SecretStr("test-sandbox-api-token-123456"),
        SANDBOX_DEPENDENCY_INSTALL_ENABLED=True,
        SANDBOX_DEPS_NETWORK="dep_egress_internal",
        SANDBOX_EGRESS_PROXY_URL="http://egress-proxy:3128",
    )
    manager = SandboxManager(settings, backend, _FakeGitHub())

    info = await manager.create_sandbox(
        run_id="run-deps-1",
        task_id="task-deps-1",
        installation_id=1,
        owner="octo",
        name="demo",
        base_sha="a" * 40,
    )
    assert info.run_id == "run-deps-1"

    installer_specs = [
        s for s in backend.created_specs if s.labels.get("agentic.kind") == "deps-install"
    ]
    assert len(installer_specs) == 1
    inst = installer_specs[0]
    assert inst.network_mode == "dep_egress_internal"
    assert inst.read_only is True
    assert inst.user == EXPECTED_SANDBOX_USER
    assert "ALL" in inst.cap_drop
    assert "--only-binary=:all:" in inst.command
    assert "--no-input" in inst.command
    assert "--disable-pip-version-check" in inst.command
    assert "httpx>=0.27" in inst.command
    assert inst.environment["HTTPS_PROXY"] == "http://egress-proxy:3128"

    sbx_specs = [s for s in backend.created_specs if s.labels.get("agentic.kind") == "sandbox"]
    assert len(sbx_specs) == 1
    sbx = sbx_specs[0]
    assert sbx.network_mode == "none"
    assert sbx.environment["PYTHONPATH"] == "/deps:/workspace:/workspace/src"
    deps_mounts = [m for m in sbx.mounts if m["target"] == "/deps"]
    assert len(deps_mounts) == 1
    assert deps_mounts[0]["read_only"] is True

    # Policy audit rejects writable /deps mount
    attrs = backend.inspect_container(info.container_id)
    attrs["Mounts"][1]["RW"] = True
    with pytest.raises(Exception, match="read-only"):
        audit_container_policy(
            attrs,
            expected_volume_name=volume_name_for_run("run-deps-1"),
            expected_run_id="run-deps-1",
            expected_deps_volume_name=deps_volume_name_for_run("run-deps-1"),
        )

    await manager.destroy_sandbox("run-deps-1")
    assert backend.volumes == {}


def test_reaper_removes_orphan_deps_volume() -> None:
    backend = _FakeDepsDockerBackend()
    expired_ts = (datetime.now(UTC) - timedelta(minutes=60)).isoformat()
    odeps = deps_volume_name_for_run("orphan-1")
    backend.create_volume(
        odeps,
        labels={
            LABEL_MANAGED: "true",
            LABEL_RUN_ID: "orphan-1",
            LABEL_CREATED_AT: expired_ts,
        },
    )
    report = reap_expired_and_orphan_sandboxes_sync(
        backend,
        max_lifetime_minutes=30,
        clean_all_orphans=False,
    )
    assert odeps in report.removed_volumes
    assert backend.volumes == {}
