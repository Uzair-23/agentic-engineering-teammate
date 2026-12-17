from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from repo_tools.sandbox_cli import execute_sandbox_request

from runner.app import create_app
from runner.config import SandboxManagerSettings
from runner.docker_adapter import ExecOutput
from tests.test_stage_a import FakeDockerBackend, FakeGitHubClient

_API_TOKEN = "super-secret-sandbox-api-token-1234"


class StageBFakeDockerBackend(FakeDockerBackend):
    """FakeDockerBackend routing in-container tool/git/exec calls for Stage B tests."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        workspace_du_bytes: int = 1024,
        exec_stdout: bytes = b"1 passed\n",
        exec_stderr: bytes = b"",
        exec_exit_code: int = 0,
        exec_delay_seconds: float = 0.0,
        oom_killed: bool = False,
    ) -> None:
        super().__init__()
        self.workspace_root = workspace_root
        self.workspace_du_bytes = workspace_du_bytes
        self.exec_stdout = exec_stdout
        self.exec_stderr = exec_stderr
        self.exec_exit_code = exec_exit_code
        self.exec_delay_seconds = exec_delay_seconds
        self.oom_killed = oom_killed

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput:
        _ = (user, workdir)
        self.exec_calls.append((container_id, cmd))

        if cmd == ["cat", "/sys/fs/cgroup/memory.events"]:
            return ExecOutput(exit_code=0, stdout=b"oom 0\noom_kill 0\n", stderr=b"")

        if cmd == ["du", "-sb", "/workspace"]:
            return ExecOutput(
                exit_code=0,
                stdout=f"{self.workspace_du_bytes}\t/workspace\n".encode(),
                stderr=b"",
            )

        if cmd[:3] == ["python", "-m", "repo_tools.sandbox_cli"]:
            op = cmd[3]
            payload = json.loads(stdin_data.decode("utf-8")) if stdin_data else {}
            payload["repo_path"] = str(self.workspace_root)
            rc, resp = execute_sandbox_request(op, payload)
            return ExecOutput(
                exit_code=rc,
                stdout=(json.dumps(resp) + "\n").encode("utf-8"),
                stderr=b"",
            )

        if cmd and cmd[0] == "git":
            if "ls-files" in cmd:
                return ExecOutput(exit_code=0, stdout=b"new_test.py\x00.env\x00", stderr=b"")
            if "add" in cmd:
                return ExecOutput(exit_code=0, stdout=b"", stderr=b"")
            if "diff" in cmd and "--numstat" in cmd:
                return ExecOutput(
                    exit_code=0,
                    stdout=b"2\t1\tapp.py\n3\t0\tnew_test.py\n1\t0\t.env\n",
                    stderr=b"",
                )
            if "diff" in cmd:
                diff_body = (
                    b"diff --git a/app.py b/app.py\n--- a/app.py\n"
                    b"+++ b/app.py\n@@ -1 +1,2 @@\n+x = 2\n"
                ) * 40
                return ExecOutput(exit_code=0, stdout=diff_body, stderr=b"")
            return ExecOutput(exit_code=0, stdout=b"", stderr=b"")

        if self.exec_delay_seconds > 0:
            time.sleep(self.exec_delay_seconds)
        if self.oom_killed:
            self.containers[container_id]["State"]["OOMKilled"] = True
        return ExecOutput(
            exit_code=self.exec_exit_code,
            stdout=self.exec_stdout,
            stderr=self.exec_stderr,
        )

    def container_stats(self, container_id: str) -> dict[str, Any]:
        _ = container_id
        return {
            "memory_stats": {"usage": 12_345_678, "limit": 1_073_741_824},
            "cpu_stats": {"cpu_usage": {"total_usage": 987_654}},
            "pids_stats": {"current": 2},
        }


def _make_client(
    tmp_path: Path,
    *,
    backend: StageBFakeDockerBackend | None = None,
    max_concurrent: int = 2,
    max_workspace_mb: int = 500,
    output_max_kb: int = 64,
    command_timeout: float = 30.0,
) -> tuple[TestClient, StageBFakeDockerBackend, Path]:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")

    be = backend or StageBFakeDockerBackend(workspace_root=ws)
    gh = FakeGitHubClient(size_kb=64)
    settings = SandboxManagerSettings(
        SANDBOX_API_TOKEN=SecretStr(_API_TOKEN),
        SANDBOX_MAX_CONCURRENT=max_concurrent,
        SANDBOX_MAX_WORKSPACE_MB=max_workspace_mb,
        SANDBOX_OUTPUT_MAX_KB=output_max_kb,
        SANDBOX_COMMAND_TIMEOUT_SECONDS=command_timeout,
    )
    app = create_app(settings, docker_backend=be, github_client=gh)
    return TestClient(app), be, ws


def _auth_headers(token: str = _API_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_payload(run_id: str = "run-abc12345") -> dict[str, Any]:
    return {
        "run_id": run_id,
        "task_id": "task-def67890",
        "installation_id": 7,
        "owner": "acme",
        "name": "widget",
        "base_sha": "a" * 40,
    }


def test_auth_required_and_constant_time_checked(tmp_path: Path) -> None:
    client, _, _ = _make_client(tmp_path)
    with client:
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200

        r_missing = client.get("/v1/sandboxes/run-1")
        assert r_missing.status_code == 401
        assert r_missing.json()["error_code"] == "UNAUTHORIZED"

        r_bad = client.get("/v1/sandboxes/run-1", headers=_auth_headers("wrong-token"))
        assert r_bad.status_code == 401

        r_not_found = client.get("/v1/sandboxes/run-1", headers=_auth_headers())
        assert r_not_found.status_code == 404
        assert r_not_found.json()["error_code"] == "SANDBOX_NOT_FOUND"


def test_create_rejects_caller_docker_params_and_enforces_concurrency(tmp_path: Path) -> None:
    client, be, _ = _make_client(tmp_path, max_concurrent=1)
    with client:
        bad_payload = {**_create_payload(), "network_mode": "bridge", "privileged": True}
        r_bad = client.post("/v1/sandboxes", json=bad_payload, headers=_auth_headers())
        assert r_bad.status_code == 422
        assert r_bad.json()["error_code"] == "REQUEST_VALIDATION_ERROR"

        r_ok = client.post("/v1/sandboxes", json=_create_payload("run-1"), headers=_auth_headers())
        assert r_ok.status_code == 201
        assert r_ok.json()["branch_name"] == "agent/taskdef6-run1"

        r_429 = client.post("/v1/sandboxes", json=_create_payload("run-2"), headers=_auth_headers())
        assert r_429.status_code == 429
        assert r_429.json()["error_code"] == "SANDBOX_CONCURRENCY_LIMIT"

        r_del = client.delete("/v1/sandboxes/run-1", headers=_auth_headers())
        assert r_del.status_code == 200
        assert be.containers == {}
        assert be.volumes == {}


def test_file_tools_apply_edits_and_diff_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client, _, ws = _make_client(tmp_path, output_max_kb=1)
    with client:
        client.post("/v1/sandboxes", json=_create_payload("run-1"), headers=_auth_headers())

        r_list = client.post("/v1/sandboxes/run-1/list-files", json={}, headers=_auth_headers())
        assert r_list.status_code == 200
        assert [f["path"] for f in r_list.json()["files"]] == ["app.py"]

        r_read = client.post(
            "/v1/sandboxes/run-1/read-file",
            json={"relative_path": "app.py", "start_line": 1, "end_line": 2},
            headers=_auth_headers(),
        )
        assert r_read.status_code == 200
        assert "return a - b" in r_read.json()["content"]

        rg_json = json.dumps(
            {
                "type": "match",
                "data": {
                    "path": {"text": str(ws / "app.py")},
                    "line_number": 1,
                    "lines": {"text": "def add(a, b):\n"},
                },
            }
        )
        monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/rg")
        fake_proc = MagicMock()
        fake_proc.returncode = 0
        fake_proc.communicate.return_value = (rg_json + "\n", "")
        monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: fake_proc)

        r_search = client.post(
            "/v1/sandboxes/run-1/search",
            json={"query": "add"},
            headers=_auth_headers(),
        )
        assert r_search.status_code == 200
        assert r_search.json()["total_matches"] == 1
        assert r_search.json()["matches"][0]["path"] == "app.py"

        r_bad_read = client.post(
            "/v1/sandboxes/run-1/read-file",
            json={"relative_path": ".env"},
            headers=_auth_headers(),
        )
        assert r_bad_read.status_code == 422
        assert r_bad_read.json()["error_code"] == "SECURITY_ERROR"

        # Failed apply-edits returns 422 with failures and leaves app.py untouched
        r_fail_edit = client.post(
            "/v1/sandboxes/run-1/apply-edits",
            json={
                "allowed_paths": ["app.py"],
                "edits": [
                    {
                        "path": "app.py",
                        "operation": "modify",
                        "replacements": [{"old_text": "NOT_PRESENT", "new_text": "x"}],
                    }
                ],
            },
            headers=_auth_headers(),
        )
        assert r_fail_edit.status_code == 422
        assert r_fail_edit.json()["error_code"] == "EDIT_FAILED"
        assert "return a - b" in (ws / "app.py").read_text(encoding="utf-8")

        # Valid apply-edits updates app.py
        r_edit = client.post(
            "/v1/sandboxes/run-1/apply-edits",
            json={
                "allowed_paths": ["app.py"],
                "edits": [
                    {
                        "path": "app.py",
                        "operation": "modify",
                        "replacements": [{"old_text": "return a - b", "new_text": "return a + b"}],
                    }
                ],
            },
            headers=_auth_headers(),
        )
        assert r_edit.status_code == 200
        assert r_edit.json()["applied"] is True
        assert "return a + b" in (ws / "app.py").read_text(encoding="utf-8")

        # Diff filters out .env and caps output at SANDBOX_OUTPUT_MAX_KB
        r_diff = client.post("/v1/sandboxes/run-1/diff", headers=_auth_headers())
        assert r_diff.status_code == 200
        diff_data = r_diff.json()
        assert diff_data["files_changed"] == 2
        assert [f["path"] for f in diff_data["files"]] == ["app.py", "new_test.py"]
        assert diff_data["truncated"] is True

        captured_logs = capsys.readouterr().out
        assert "run_id=run-1" in captured_logs
        assert "operation=apply_edits" in captured_logs
        assert "duration_ms=" in captured_logs
        assert _API_TOKEN not in captured_logs


def test_exec_policy_output_cap_oom_timeout_and_workspace_watchdog(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    be = StageBFakeDockerBackend(
        workspace_root=ws,
        exec_stdout=b"A" * 2048,
        exec_stderr=b"B" * 1024,
        exec_exit_code=137,
        oom_killed=True,
    )
    client, _, _ = _make_client(tmp_path, backend=be, output_max_kb=1, max_workspace_mb=10)
    with client:
        client.post("/v1/sandboxes", json=_create_payload("run-exec"), headers=_auth_headers())

        # Disallowed commands rejected before touching container
        calls_before = len(be.exec_calls)
        r_disallowed = client.post(
            "/v1/sandboxes/run-exec/exec",
            json={"command": "bash -c 'pytest'"},
            headers=_auth_headers(),
        )
        assert r_disallowed.status_code == 422
        assert r_disallowed.json()["error_code"] == "COMMAND_NOT_ALLOWED"
        assert len(be.exec_calls) == calls_before

        # Allowed ruff command runs as argv array, caps output, reports OOM and stats
        r_exec = client.post(
            "/v1/sandboxes/run-exec/exec",
            json={"command": "ruff check app.py"},
            headers=_auth_headers(),
        )
        assert r_exec.status_code == 200
        body = r_exec.json()
        assert body["argv"] == ["ruff", "check", "app.py"]
        assert body["truncated"] is True
        assert len(body["stdout"].encode("utf-8")) + len(body["stderr"].encode("utf-8")) <= 1024
        assert body["oom_killed"] is True
        assert body["resource_usage"]["memory_usage_bytes"] == 12_345_678

        # Workspace size watchdog breach destroys sandbox and returns 413
        be.workspace_du_bytes = 20 * 1024 * 1024
        r_ws = client.post(
            "/v1/sandboxes/run-exec/exec",
            json={"command": "python -m compileall app.py"},
            headers=_auth_headers(),
        )
        assert r_ws.status_code == 413
        assert r_ws.json()["error_code"] == "SANDBOX_WORKSPACE_LIMIT_EXCEEDED"
        assert be.containers == {}
        assert be.volumes == {}


def test_exec_timeout_destroys_sandbox(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    be = StageBFakeDockerBackend(workspace_root=ws, exec_delay_seconds=0.5)
    client, _, _ = _make_client(tmp_path, backend=be, command_timeout=0.05)
    with client:
        client.post("/v1/sandboxes", json=_create_payload("run-to"), headers=_auth_headers())
        r_to = client.post(
            "/v1/sandboxes/run-to/exec",
            json={"command": "pytest -q"},
            headers=_auth_headers(),
        )
        assert r_to.status_code == 200
        data = r_to.json()
        assert data["timed_out"] is True
        assert data["sandbox_destroyed"] is True
        assert be.containers == {}
        assert be.volumes == {}
