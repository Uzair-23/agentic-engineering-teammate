from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from github_client import GitHubRepository

from checkout import (
    GitAuthenticationLeakError,
    GitCheckoutFailedError,
    RepositoryFileCountLimitError,
    RepositorySizeLimitError,
    WorkspacePathError,
    checkout_repository,
    cleanup,
    validate_workspace_path,
)
from checkout.__main__ import main as cli_main
from checkout.askpass import build_git_env, get_askpass_path
from checkout.config import CheckoutSettings
from checkout.service import CheckoutReport, _verify_git_config_clean


class MockCheckoutGitHubClient:
    """Mocked GitHubClient returning repo metadata and a dummy installation token."""

    def __init__(
        self,
        *,
        size_kb: int = 16,
        default_branch: str = "main",
        token: str = "ghs_mock_installation_token_secret",
    ) -> None:
        self.size_kb = size_kb
        self.default_branch = default_branch
        self.token = token
        self.token_calls = 0

    async def get_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
    ) -> GitHubRepository:
        return GitHubRepository(
            id=12345,
            owner=owner,
            name=repo,
            full_name=f"{owner}/{repo}",
            default_branch=self.default_branch,
            language="Python",
            size_kb=self.size_kb,
        )

    async def get_installation_token(self, installation_id: int) -> str:
        self.token_calls += 1
        return self.token


def _run_git_fixture(args: list[str], *, cwd: Path | None = None) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_bare_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    work = tmp_path / "seed-work"
    bare = tmp_path / "remote.git"
    work.mkdir()
    _run_git_fixture(["init", "-b", "main"], cwd=work)

    for rel_path, content in files.items():
        target = work / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    _run_git_fixture(["add", "."], cwd=work)
    _run_git_fixture(["commit", "-m", "initial commit"], cwd=work)
    sha = _run_git_fixture(["rev-parse", "HEAD"], cwd=work)

    _run_git_fixture(["clone", "--bare", str(work), str(bare)])
    return bare, sha


def test_validate_workspace_path_rejects_traversal_and_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()

    for bad_id in ("", ".", "..", "../escape", "a/b", "a\\b", ".hidden", "bad\x00id"):
        with pytest.raises(WorkspacePathError):
            validate_workspace_path(root, bad_id)

    run_dir, repo_dir = validate_workspace_path(root, "run-123")
    assert run_dir == (root / "run-123").resolve()
    assert repo_dir == (root / "run-123" / "repo").resolve()

    # Verify symlink rejection deterministically even on hosts without symlink privileges.
    real_is_symlink = Path.is_symlink

    def _fake_is_symlink(path: Path) -> bool:
        if path.name == "sym-run":
            return True
        return real_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    with pytest.raises(WorkspacePathError):
        validate_workspace_path(root, "sym-run")


def test_git_askpass_reads_token_from_env_only() -> None:
    secret_token = "ghs_askpass_secret_token_999"
    env = build_git_env(secret_token)
    askpass = get_askpass_path()

    user_proc = subprocess.run(
        [sys.executable, str(askpass), "Username for 'https://github.com':"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert user_proc.stdout.strip() == "x-access-token"

    pass_proc = subprocess.run(
        [sys.executable, str(askpass), "Password for 'https://x-access-token@github.com':"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert pass_proc.stdout.strip() == secret_token


@pytest.mark.asyncio
async def test_checkout_bare_repo_verifies_markers_and_clean_git_config(tmp_path: Path) -> None:
    bare_repo, expected_sha = _create_bare_repo(
        tmp_path,
        {
            "pyproject.toml": "[project]\nname='sample'\n",
            "requirements-dev.txt": "pytest\n",
            "pytest.ini": "[pytest]\n",
            "setup.py": "raise RuntimeError('setup.py must never be executed during checkout!')\n",
            "tests/conftest.py": "import sys\nsys.exit(99)\n",
            "tests/test_app.py": "def test_ok(): assert True\n",
            "app.py": "x = 1\n",
        },
    )
    workspace_root = tmp_path / "workspace"
    token = "ghs_secret_never_in_git_config"
    client = MockCheckoutGitHubClient(size_kb=32, default_branch="main", token=token)

    report = await checkout_repository(
        client,
        installation_id=77,
        owner="acme",
        name="sample",
        workspace_root=workspace_root,
        repo_max_size_mb=50,
        repo_max_file_count=100,
        unique_id="run-ok",
        remote_url_override=bare_repo.as_uri(),
        allow_file_protocol=True,
    )

    assert report.commit_sha == expected_sha
    assert report.default_branch == "main"
    assert report.file_count == 7
    assert report.size_bytes > 0
    assert report.detected_markers == [
        "pyproject.toml",
        "pytest_config",
        "requirements*.txt",
        "setup.py",
        "tests/",
    ]
    assert report.detected_language == "python"

    repo_dir = Path(report.workspace_path)
    git_config = (repo_dir / ".git" / "config").read_text(encoding="utf-8")
    assert token not in git_config
    assert "x-access-token" not in git_config

    cleanup(repo_dir.parent, workspace_root=workspace_root)
    assert not repo_dir.parent.exists()


@pytest.mark.asyncio
async def test_protocol_file_blocked_by_default_and_cleans_up_on_failure(tmp_path: Path) -> None:
    bare_repo, _ = _create_bare_repo(tmp_path, {"README.md": "hello\n"})
    workspace_root = tmp_path / "workspace"
    client = MockCheckoutGitHubClient()

    with pytest.raises(GitCheckoutFailedError):
        await checkout_repository(
            client,
            installation_id=77,
            owner="acme",
            name="sample",
            workspace_root=workspace_root,
            unique_id="run-blocked-file",
            remote_url_override=bare_repo.as_uri(),
            allow_file_protocol=False,
        )

    assert not (workspace_root / "run-blocked-file").exists()


@pytest.mark.asyncio
async def test_size_limit_and_file_count_limit_enforced_with_cleanup(tmp_path: Path) -> None:
    bare_repo, _ = _create_bare_repo(
        tmp_path,
        {"a.py": "1\n", "b.py": "2\n", "c.py": "3\n", "d.py": "4\n"},
    )
    workspace_root = tmp_path / "workspace"

    oversized_client = MockCheckoutGitHubClient(size_kb=51 * 1024)
    with pytest.raises(RepositorySizeLimitError):
        await checkout_repository(
            oversized_client,
            installation_id=77,
            owner="acme",
            name="huge",
            workspace_root=workspace_root,
            repo_max_size_mb=50,
            unique_id="run-too-big",
            remote_url_override=bare_repo.as_uri(),
            allow_file_protocol=True,
        )
    assert oversized_client.token_calls == 0
    assert not (workspace_root / "run-too-big").exists()

    normal_client = MockCheckoutGitHubClient(size_kb=10)
    with pytest.raises(RepositoryFileCountLimitError):
        await checkout_repository(
            normal_client,
            installation_id=77,
            owner="acme",
            name="many-files",
            workspace_root=workspace_root,
            repo_max_size_mb=50,
            repo_max_file_count=3,
            unique_id="run-too-many-files",
            remote_url_override=bare_repo.as_uri(),
            allow_file_protocol=True,
        )
    assert not (workspace_root / "run-too-many-files").exists()


def test_verify_git_config_clean_detects_token_leak(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    git_dir = repo_dir / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = https://x-access-token:ghs_leak@github.com/a/b.git\n',
        encoding="utf-8",
    )

    with pytest.raises(GitAuthenticationLeakError):
        _verify_git_config_clean(repo_dir, "ghs_leak")


def test_cli_outputs_json_report_and_handles_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pem_path = tmp_path / "dummy.pem"
    pem_path.write_text("placeholder", encoding="utf-8")

    fake_settings = CheckoutSettings(
        GITHUB_APP_ID=123,
        GITHUB_APP_PRIVATE_KEY_PATH=pem_path,
        CHECKOUT_WORKSPACE_ROOT=tmp_path / "ws",
    )
    monkeypatch.setattr("checkout.__main__.load_checkout_settings", lambda: fake_settings)

    async def _fake_checkout(*_args: Any, **_kwargs: Any) -> CheckoutReport:
        return CheckoutReport(
            commit_sha="a" * 40,
            default_branch="main",
            file_count=4,
            size_bytes=200,
            detected_markers=["pyproject.toml", "tests/"],
            detected_language="python",
            workspace_path=str(tmp_path / "ws" / "abc" / "repo"),
        )

    monkeypatch.setattr("checkout.__main__.checkout_repository", _fake_checkout)

    exit_code = cli_main(["--installation-id", "77", "--owner", "acme", "--name", "widget"])
    assert exit_code == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["commit_sha"] == "a" * 40
    assert parsed["detected_language"] == "python"

    async def _failing_checkout(*_args: Any, **_kwargs: Any) -> CheckoutReport:
        raise RepositorySizeLimitError("Repository size exceeds limit")

    monkeypatch.setattr("checkout.__main__.checkout_repository", _failing_checkout)
    err_code = cli_main(["--installation-id", "77", "--owner", "acme", "--name", "widget"])
    assert err_code == 1
    err_captured = capsys.readouterr()
    assert "RepositorySizeLimitError" in err_captured.err
