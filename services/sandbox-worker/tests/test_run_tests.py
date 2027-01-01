from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from runner.app import create_app
from runner.config import SandboxManagerSettings
from runner.docker_adapter import ContainerSpec, ExecOutput
from runner.policy_audit import (
    EXPECTED_SANDBOX_USER,
    LABEL_BASE_SHA,
    LABEL_BRANCH,
    LABEL_CREATED_AT,
    LABEL_MANAGED,
    LABEL_RUN_ID,
    LABEL_TASK_ID,
)
from runner.test_runner import JUNIT_XML_FIXED_PATH

_BASE_SHA = "a" * 40
_TOKEN = "test-sandbox-api-token-123456"


class MockRunTestsDockerBackend:
    """Mock DockerBackend simulating pytest, JUnit XML, git stash/restore, and timeouts."""

    def __init__(self) -> None:
        self.run_id = "run-tests-1"
        self.cid = "cid-run-tests-1"
        self.containers: dict[str, dict[str, Any]] = {
            self.cid: {
                "Id": self.cid,
                "Config": {
                    "User": EXPECTED_SANDBOX_USER,
                    "Labels": {
                        LABEL_MANAGED: "true",
                        "agentic.kind": "sandbox",
                        LABEL_RUN_ID: self.run_id,
                        LABEL_TASK_ID: "task-1",
                        LABEL_BASE_SHA: _BASE_SHA,
                        LABEL_BRANCH: "agent/task1-run1",
                        LABEL_CREATED_AT: datetime.now(UTC).isoformat(),
                    },
                },
                "State": {"Status": "running", "OOMKilled": False},
            }
        }
        self.exec_history: list[list[str]] = []
        self.pytest_exit_code = 0
        self.pytest_stdout = b"2 passed in 0.12s\n"
        self.pytest_stderr = b""
        self.junit_xml: bytes | None = None
        self.timeout_on_pytest = False
        self.oom_killed = False
        self.stashed_diff_bytes = b"diff --git a/app.py b/app.py\n+x = 1\n"
        self.current_diff_bytes = self.stashed_diff_bytes
        self.dirty = True
        self.corrupt_diff_on_restore = False

    def ping(self) -> bool:
        return True

    def create_volume(self, name: str, *, labels: dict[str, str]) -> dict[str, Any]:
        return {"Name": name, "Labels": labels}

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        pass

    def list_volumes(self, *, label_filters: list[str] | None = None) -> list[dict[str, Any]]:
        return []

    def create_and_start_container(self, spec: ContainerSpec) -> str:
        return self.cid

    def wait_container(self, container_id: str, *, timeout_seconds: float) -> int:
        return 0

    def get_container_logs(
        self, container_id: str, *, stdout: bool = True, stderr: bool = True
    ) -> tuple[bytes, bytes]:
        return b"", b""

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        attrs = dict(self.containers[container_id])
        attrs["State"] = {"Status": "running", "OOMKilled": self.oom_killed}
        return attrs

    def remove_container(self, container_id: str, *, force: bool = True) -> None:
        self.containers.pop(container_id, None)

    def list_containers(
        self, *, all_containers: bool = True, label_filters: list[str] | None = None
    ) -> list[dict[str, Any]]:
        return list(self.containers.values())

    def container_stats(self, container_id: str) -> dict[str, Any]:
        return {
            "memory_stats": {"usage": 1024, "limit": 1024 * 1024},
            "cpu_stats": {"cpu_usage": {"total_usage": 5000}},
            "pids_stats": {"current": 2},
        }

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput:
        self.exec_history.append(cmd)

        if cmd == ["cat", "/sys/fs/cgroup/memory.events"]:
            return ExecOutput(0, b"oom 0\noom_kill 0\n", b"")
        if cmd == ["du", "-sb", "/workspace"]:
            return ExecOutput(0, b"1024\t/workspace\n", b"")
        if cmd[:2] == ["rm", "-f"]:
            return ExecOutput(0, b"", b"")
        if cmd == ["cat", JUNIT_XML_FIXED_PATH]:
            if self.junit_xml is not None:
                return ExecOutput(0, self.junit_xml, b"")
            return ExecOutput(1, b"", b"No such file")

        # Git commands for baseline stash/restore and diff hash
        if cmd[0] == "git":
            if "ls-files" in cmd:
                return ExecOutput(0, b"", b"")
            if "diff" in cmd:
                return ExecOutput(0, self.current_diff_bytes, b"")
            if "status" in cmd:
                return ExecOutput(0, b" M app.py\n" if self.dirty else b"", b"")
            if "stash" in cmd and "push" in cmd:
                self.dirty = False
                self.current_diff_bytes = b""
                return ExecOutput(0, b"Saved working directory\n", b"")
            if "reset" in cmd:
                self.current_diff_bytes = b""
                return ExecOutput(0, b"", b"")
            if "clean" in cmd:
                return ExecOutput(0, b"", b"")
            if "stash" in cmd and "pop" in cmd:
                self.dirty = True
                if self.corrupt_diff_on_restore:
                    self.current_diff_bytes = b"diff --git a/app.py b/app.py\n+corrupted = 999\n"
                else:
                    self.current_diff_bytes = self.stashed_diff_bytes
                return ExecOutput(0, b"", b"")

        # Pytest execution
        if cmd[:3] == ["python", "-m", "pytest"]:
            if self.timeout_on_pytest:
                import time

                time.sleep(0.2)
            return ExecOutput(self.pytest_exit_code, self.pytest_stdout, self.pytest_stderr)

        return ExecOutput(0, b"", b"")


def _make_client(
    backend: MockRunTestsDockerBackend,
    *,
    relevant_timeout: float = 120.0,
) -> TestClient:
    settings = SandboxManagerSettings(
        SANDBOX_API_TOKEN=SecretStr(_TOKEN),
        TEST_RELEVANT_TIMEOUT_SECONDS=relevant_timeout,
    )
    app = create_app(settings, docker_backend=backend)
    return TestClient(app)


def test_run_tests_parses_junit_xml_from_fixed_path() -> None:
    backend = MockRunTestsDockerBackend()
    backend.pytest_exit_code = 1
    backend.junit_xml = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<testsuite name="pytest" tests="3" failures="1" errors="0" skipped="1">'
        b'<testcase classname="tests.test_calc" name="test_add" />'
        b'<testcase classname="tests.test_calc" name="test_sub" '
        b'file="tests/test_calc.py" line="10">'
        b'<failure message="AssertionError: 2 != 3">'
        b'File "/workspace/app/calc.py", line 5, in sub\nassert 2 == 3'
        b"</failure></testcase>"
        b"</testsuite>"
    )
    client = _make_client(backend)
    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": ["tests/test_calc.py"], "mode": "relevant"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["exit_code"] == 1
    assert data["xml_parsed"] is True
    assert data["counts"] == {"passed": 1, "failed": 1, "errors": 0, "skipped": 1}
    assert len(data["failures"]) == 1
    assert data["failures"][0]["test_id"] == "tests/test_calc.py::test_sub"
    assert data["failures"][0]["repo_frames"] == ["app/calc.py:5"]
    assert data["argv"][:6] == [
        "python",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
    ]


def test_run_tests_falls_back_to_text_when_xml_missing() -> None:
    backend = MockRunTestsDockerBackend()
    backend.pytest_exit_code = 1
    backend.junit_xml = None
    backend.pytest_stdout = (
        b"FAILED tests/test_calc.py::test_mul - AssertionError: 4 != 5\n"
        b"1 failed, 2 passed in 0.09s\n"
    )
    client = _make_client(backend)
    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": "all", "mode": "broad"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["xml_parsed"] is False
    assert data["counts"] == {"passed": 2, "failed": 1, "errors": 0, "skipped": 0}
    assert data["failures"][0]["test_id"] == "tests/test_calc.py::test_mul"


@pytest.mark.parametrize(
    "payload",
    [
        {"scope": ["../etc/passwd"], "mode": "relevant"},
        {"scope": [".git/config"], "mode": "relevant"},
        {"scope": ["tests/test_a.py;rm -rf /"], "mode": "relevant"},
        {"scope": [], "mode": "relevant"},
        {"scope": "all", "mode": "rerun_failed"},
    ],
)
def test_run_tests_rejects_unsafe_paths_and_invalid_templates(payload: dict[str, Any]) -> None:
    backend = MockRunTestsDockerBackend()
    client = _make_client(backend)
    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=payload,
    )
    assert resp.status_code == 422


def test_baseline_restores_diff_hash_even_when_tests_crash() -> None:
    backend = MockRunTestsDockerBackend()
    backend.pytest_exit_code = 2  # collection crash on base commit
    expected_hash = hashlib.sha256(backend.stashed_diff_bytes).hexdigest()
    client = _make_client(backend)

    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": ["tests/test_calc.py"], "mode": "relevant", "baseline": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["exit_code"] == 2
    assert data["diff_hash_before"] == expected_hash
    assert data["diff_hash_after"] == expected_hash
    assert backend.current_diff_bytes == backend.stashed_diff_bytes


def test_baseline_raises_state_mismatch_if_restore_alters_diff() -> None:
    backend = MockRunTestsDockerBackend()
    backend.corrupt_diff_on_restore = True
    client = _make_client(backend)

    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": ["tests/test_calc.py"], "mode": "relevant", "baseline": True},
    )
    assert resp.status_code == 409
    assert resp.json()["error_code"] == "SANDBOX_STATE_MISMATCH"


def test_baseline_timeout_destroys_sandbox_cleanly() -> None:
    backend = MockRunTestsDockerBackend()
    backend.timeout_on_pytest = True
    client = _make_client(backend, relevant_timeout=0.05)

    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": ["tests/test_calc.py"], "mode": "relevant", "baseline": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["timed_out"] is True
    assert data["sandbox_destroyed"] is True
    assert backend.containers == {}


def test_baseline_stash_resets_index_and_sets_git_identity() -> None:
    backend = MockRunTestsDockerBackend()
    client = _make_client(backend)

    resp = client.post(
        "/v1/sandboxes/run-tests-1/run-tests",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={"scope": ["tests/test_calc.py"], "mode": "relevant", "baseline": True},
    )
    assert resp.status_code == 200

    reset_idx = next(
        i for i, cmd in enumerate(backend.exec_history) if "reset" in cmd and "-q" in cmd
    )
    stash_idx = next(
        i for i, cmd in enumerate(backend.exec_history) if "stash" in cmd and "push" in cmd
    )
    assert reset_idx < stash_idx
    stash_cmd = backend.exec_history[stash_idx]
    assert "user.name=sandbox" in stash_cmd
    assert "user.email=sandbox@localhost" in stash_cmd
