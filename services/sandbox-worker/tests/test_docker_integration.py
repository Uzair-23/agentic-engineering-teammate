from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from runner.app import create_app
from runner.config import SandboxManagerSettings
from runner.docker_adapter import DockerSDKBackend


@pytest.mark.docker
@pytest.mark.asyncio
async def test_real_docker_stage_b_end_to_end() -> None:
    """Opt-in integration test exercising Stage B tools & exec against real Docker."""
    token = "integration-test-sandbox-token-1234"
    settings = SandboxManagerSettings(
        SANDBOX_API_TOKEN=SecretStr(token),
        SANDBOX_MAX_CONCURRENT=2,
        SANDBOX_COMMAND_TIMEOUT_SECONDS=30.0,
    )
    backend = DockerSDKBackend()
    app = create_app(settings, docker_backend=backend)
    run_id = f"it-{uuid.uuid4().hex[:10]}"
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        manager = app.state.sandbox_manager
        await manager.create_sample_sandbox_for_selftest(
            run_id=run_id,
            task_id="task-it1234",
            sample_files={
                "pyproject.toml": (
                    '[project]\nname = "it"\nversion = "0.1.0"\n'
                    '[tool.pytest.ini_options]\npythonpath = ["."]\n'
                ),
                "app.py": "def add(a: int, b: int) -> int:\n    return a - b\n",
                "tests/test_app.py": (
                    "from app import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n"
                ),
            },
        )
        try:
            r_list = client.post(f"/v1/sandboxes/{run_id}/list-files", json={}, headers=headers)
            assert r_list.status_code == 200
            paths = [f["path"] for f in r_list.json()["files"]]
            assert "app.py" in paths

            r_exec_fail = client.post(
                f"/v1/sandboxes/{run_id}/exec",
                json={"command": "pytest -q tests/test_app.py"},
                headers=headers,
            )
            assert r_exec_fail.status_code == 200
            assert r_exec_fail.json()["exit_code"] == 1

            r_edit = client.post(
                f"/v1/sandboxes/{run_id}/apply-edits",
                json={
                    "allowed_paths": ["app.py"],
                    "edits": [
                        {
                            "path": "app.py",
                            "operation": "modify",
                            "replacements": [
                                {"old_text": "return a - b", "new_text": "return a + b"}
                            ],
                        }
                    ],
                },
                headers=headers,
            )
            assert r_edit.status_code == 200
            assert r_edit.json()["applied"] is True

            r_diff = client.post(f"/v1/sandboxes/{run_id}/diff", headers=headers)
            assert r_diff.status_code == 200
            assert r_diff.json()["files_changed"] == 1
            assert "+    return a + b" in r_diff.json()["diff_text"]

            for cmd in (
                "ruff check app.py",
                "python -m compileall -q app.py",
                "pytest -q tests/test_app.py",
            ):
                r_ok = client.post(
                    f"/v1/sandboxes/{run_id}/exec",
                    json={"command": cmd},
                    headers=headers,
                )
                assert r_ok.status_code == 200
                assert r_ok.json()["exit_code"] == 0
        finally:
            client.delete(f"/v1/sandboxes/{run_id}", headers=headers)
