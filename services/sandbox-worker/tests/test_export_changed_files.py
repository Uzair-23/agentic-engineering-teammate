from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr
from repo_tools.sandbox_cli import execute_sandbox_request

from runner.app import create_app
from runner.config import SandboxManagerSettings
from runner.docker_adapter import ExecOutput
from tests.test_stage_a import FakeDockerBackend, FakeGitHubClient

_API_TOKEN = "super-secret-sandbox-api-token-1234"
_BASE_SHA = "a" * 40


class ExportFakeDockerBackend(FakeDockerBackend):
    """FakeDockerBackend simulating git diff --raw/--numstat and repo_tools export-files."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        raw_diff_stdout: bytes,
        numstat_stdout: bytes = b"1\t0\tapp/calc.py\n",
        unified_diff_stdout: bytes = b"diff --git a/app/calc.py b/app/calc.py\n+x = 1\n",
    ) -> None:
        super().__init__()
        self.workspace_root = workspace_root
        self.raw_diff_stdout = raw_diff_stdout
        self.numstat_stdout = numstat_stdout
        self.unified_diff_stdout = unified_diff_stdout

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

        if cmd == ["du", "-sb", "/workspace"]:
            return ExecOutput(exit_code=0, stdout=b"1024\t/workspace\n", stderr=b"")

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
            if "ls-files" in cmd or "add" in cmd:
                return ExecOutput(exit_code=0, stdout=b"", stderr=b"")
            if "diff" in cmd and "--raw" in cmd:
                return ExecOutput(exit_code=0, stdout=self.raw_diff_stdout, stderr=b"")
            if "diff" in cmd and "--numstat" in cmd:
                return ExecOutput(exit_code=0, stdout=self.numstat_stdout, stderr=b"")
            if "diff" in cmd:
                return ExecOutput(exit_code=0, stdout=self.unified_diff_stdout, stderr=b"")
            return ExecOutput(exit_code=0, stdout=b"", stderr=b"")

        return ExecOutput(exit_code=0, stdout=b"", stderr=b"")


def _make_export_client(
    tmp_path: Path,
    backend: ExportFakeDockerBackend,
    *,
    max_files: int = 20,
    max_file_bytes: int = 262_144,
    max_total_bytes: int = 1_048_576,
) -> tuple[TestClient, str]:
    settings = SandboxManagerSettings(
        ENVIRONMENT="test",
        SANDBOX_API_TOKEN=SecretStr(_API_TOKEN),
        SANDBOX_EXPORT_MAX_FILES=max_files,
        SANDBOX_EXPORT_MAX_FILE_BYTES=max_file_bytes,
        SANDBOX_EXPORT_MAX_TOTAL_BYTES=max_total_bytes,
    )
    app = create_app(settings, docker_backend=backend, github_client=FakeGitHubClient())
    client = TestClient(app)
    resp = client.post(
        "/v1/sandboxes",
        headers={"Authorization": f"Bearer {_API_TOKEN}"},
        json={
            "run_id": "run-exp-1",
            "task_id": "task-exp-1",
            "installation_id": 77,
            "owner": "acme",
            "name": "widget",
            "base_sha": _BASE_SHA,
        },
    )
    assert resp.status_code == 201
    return client, "run-exp-1"


def test_export_changed_files_happy_path(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    content = b"def add(a: int, b: int) -> int:\n    return a + b\n"
    (tmp_path / "app" / "calc.py").write_bytes(content)

    raw_entry = b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40 + b" M\x00app/calc.py\x00"
    backend = ExportFakeDockerBackend(
        workspace_root=tmp_path,
        raw_diff_stdout=raw_entry,
    )
    client, run_id = _make_export_client(tmp_path, backend)

    resp = client.post(
        f"/v1/sandboxes/{run_id}/export-changed-files",
        headers={"Authorization": f"Bearer {_API_TOKEN}"},
        json={"allowed_paths": ["app/calc.py"]},
    )
    assert resp.status_code == 200
    data: dict[str, Any] = resp.json()
    assert data["base_sha"] == _BASE_SHA
    assert len(data["diff_hash"]) == 64
    assert data["total_bytes"] == len(content)
    assert len(data["files"]) == 1
    f = data["files"][0]
    assert f["path"] == "app/calc.py"
    assert f["size"] == len(content)
    assert f["sha256"] == hashlib.sha256(content).hexdigest()
    assert base64.b64decode(f["content_base64"]) == content


def test_export_changed_files_refuses_symlinks_modes_deletes_binary_scope_and_caps(
    tmp_path: Path,
) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "calc.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "app" / "bin.bin").write_bytes(b"\x00\x01\x02")

    cases: list[tuple[bytes, bytes, list[str], int, str, dict[str, int]]] = [
        # Symlink (mode 120000)
        (
            b":120000 120000 " + b"1" * 40 + b" " + b"2" * 40 + b" M\x00app/calc.py\x00",
            b"1\t0\tapp/calc.py\n",
            ["app/calc.py"],
            422,
            "EXPORT_SYMLINK_FORBIDDEN",
            {},
        ),
        # Mode change (100644 -> 100755)
        (
            b":100644 100755 " + b"1" * 40 + b" " + b"2" * 40 + b" M\x00app/calc.py\x00",
            b"1\t0\tapp/calc.py\n",
            ["app/calc.py"],
            422,
            "EXPORT_MODE_CHANGE_FORBIDDEN",
            {},
        ),
        # Deleted file (status D)
        (
            b":100644 000000 " + b"1" * 40 + b" " + b"0" * 40 + b" D\x00app/calc.py\x00",
            b"0\t1\tapp/calc.py\n",
            ["app/calc.py"],
            422,
            "EXPORT_DELETED_FORBIDDEN",
            {},
        ),
        # Binary numstat
        (
            b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40 + b" M\x00app/calc.py\x00",
            b"-\t-\tapp/calc.py\x00",
            ["app/calc.py"],
            422,
            "BINARY_FILE_NOT_ALLOWED",
            {},
        ),
        # Binary NUL bytes read inside container
        (
            b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40 + b" A\x00app/bin.bin\x00",
            b"1\t0\tapp/bin.bin\n",
            ["app/bin.bin"],
            422,
            "BINARY_FILE_NOT_ALLOWED",
            {},
        ),
        # Outside approved scope
        (
            b":100644 100644 " + b"1" * 40 + b" " + b"2" * 40 + b" M\x00app/calc.py\x00",
            b"1\t0\tapp/calc.py\n",
            ["app/other.py"],
            422,
            "SCOPE_VIOLATION",
            {},
        ),
        # Over file count cap
        (
            (
                b":100644 100644 "
                + b"1" * 40
                + b" "
                + b"2" * 40
                + b" M\x00app/calc.py\x00"
                + b":100644 100644 "
                + b"1" * 40
                + b" "
                + b"2" * 40
                + b" A\x00app/extra.py\x00"
            ),
            b"1\t0\tapp/calc.py\n",
            ["app/calc.py", "app/extra.py"],
            413,
            "EXPORT_LIMIT_EXCEEDED",
            {"max_files": 1},
        ),
    ]

    for raw_diff, numstat, allowed, expected_status, expected_code, caps in cases:
        backend = ExportFakeDockerBackend(
            workspace_root=tmp_path,
            raw_diff_stdout=raw_diff,
            numstat_stdout=numstat,
        )
        client, run_id = _make_export_client(tmp_path, backend, **caps)
        resp = client.post(
            f"/v1/sandboxes/{run_id}/export-changed-files",
            headers={"Authorization": f"Bearer {_API_TOKEN}"},
            json={"allowed_paths": allowed},
        )
        assert resp.status_code == expected_status, resp.text
        assert resp.json()["error_code"] == expected_code
