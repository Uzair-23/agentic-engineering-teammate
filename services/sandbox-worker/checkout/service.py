from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shutil
import stat
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from github_client import GitHubRepository
from pydantic import BaseModel

from checkout.askpass import build_git_env
from checkout.exceptions import (
    GitAuthenticationLeakError,
    GitCheckoutFailedError,
    GitCheckoutTimeoutError,
    RepositoryFileCountLimitError,
    RepositorySizeLimitError,
    WorkspacePathError,
)

_SAFE_UNIQUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CREDENTIAL_URL_RE = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")
_PYTEST_FILENAMES = frozenset({"pytest.ini", ".pytest.ini", "conftest.py", "tox.ini", "setup.cfg"})


class CheckoutGitHubClient(Protocol):
    """Minimal read-only GitHub client interface needed for sandbox checkout."""

    async def get_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
    ) -> GitHubRepository: ...

    async def get_installation_token(self, installation_id: int) -> str: ...


class CheckoutReport(BaseModel):
    """Structured metadata report emitted after a safe, read-only checkout."""

    commit_sha: str
    default_branch: str
    file_count: int
    size_bytes: int
    detected_markers: list[str]
    detected_language: str
    workspace_path: str


def _validate_repo_segment(value: str, name: str) -> str:
    stripped = value.strip()
    if not stripped or stripped in {".", ".."} or not _SAFE_REPO_SEGMENT_RE.fullmatch(stripped):
        raise ValueError(f"{name} contains invalid characters")
    return stripped


def validate_workspace_path(workspace_root: Path, unique_id: str) -> tuple[Path, Path]:
    """Validate that <workspace_root>/<unique_id>/repo resolves strictly inside workspace_root."""
    if not unique_id or "\x00" in unique_id or unique_id in {".", ".."}:
        raise WorkspacePathError("Invalid workspace unique_id")
    if not _SAFE_UNIQUE_ID_RE.fullmatch(unique_id):
        raise WorkspacePathError("Workspace unique_id contains disallowed path characters")

    resolved_root = workspace_root.resolve()
    raw_run_dir = resolved_root / unique_id
    if raw_run_dir.is_symlink():
        raise WorkspacePathError("Workspace run directory must not be a symlink")

    run_dir = raw_run_dir.resolve()
    if not run_dir.is_relative_to(resolved_root) or run_dir == resolved_root:
        raise WorkspacePathError("Workspace run directory escapes CHECKOUT_WORKSPACE_ROOT")

    raw_repo_dir = run_dir / "repo"
    if raw_repo_dir.is_symlink():
        raise WorkspacePathError("Workspace repo directory must not be a symlink")

    repo_dir = raw_repo_dir.resolve()
    if not repo_dir.is_relative_to(run_dir) or repo_dir == run_dir:
        raise WorkspacePathError("Workspace repo directory escapes run directory")

    return run_dir, repo_dir


def _handle_remove_readonly(
    func: Callable[[str], None],
    path: str,
    _exc: BaseException,
) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def cleanup(run_dir: Path, *, workspace_root: Path | None = None) -> None:
    """Safely remove a checkout workspace directory."""
    if workspace_root is not None:
        resolved_root = workspace_root.resolve()
        resolved_run = run_dir.resolve()
        if not resolved_run.is_relative_to(resolved_root) or resolved_run == resolved_root:
            raise WorkspacePathError("Refusing to clean up path outside CHECKOUT_WORKSPACE_ROOT")

    if run_dir.is_symlink():
        run_dir.unlink(missing_ok=True)
        return

    if run_dir.exists():
        shutil.rmtree(run_dir, onexc=_handle_remove_readonly)


async def _run_git(
    args: list[str],
    *,
    env: dict[str, str],
    timeout_seconds: float,
    token: str,
) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise GitCheckoutTimeoutError(
            f"git command timed out after {timeout_seconds:.1f}s"
        ) from exc

    stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
    if token:
        stderr_text = stderr_text.replace(token, "[REDACTED]")

    if proc.returncode != 0:
        raise GitCheckoutFailedError(
            f"git failed with exit code {proc.returncode}: {stderr_text or 'no stderr'}"
        )

    return stdout_text


def _verify_git_config_clean(repo_dir: Path, token: str) -> None:
    config_path = repo_dir / ".git" / "config"
    if not config_path.is_file():
        raise GitCheckoutFailedError("Cloned repository is missing .git/config")
    content = config_path.read_text(encoding="utf-8", errors="replace")
    if token and token in content:
        raise GitAuthenticationLeakError("Installation token was persisted into .git/config")
    if "x-access-token" in content or _CREDENTIAL_URL_RE.search(content):
        raise GitAuthenticationLeakError("Embedded credentials were detected in .git/config")


def _inspect_repo_tree(repo_dir: Path) -> tuple[int, int, list[str], str]:
    """Inspect only file and directory names/sizes without executing or importing repo code."""
    file_count = 0
    size_bytes = 0
    markers: set[str] = set()
    has_python_file = False

    for current_root, dirnames, filenames in os.walk(repo_dir, followlinks=False):
        # Never count .git internal files or descend into .git.
        dirnames[:] = [d for d in dirnames if d != ".git"]
        if "tests" in dirnames:
            markers.add("tests/")

        root_path = Path(current_root)
        for filename in filenames:
            full_path = root_path / filename
            st = os.lstat(full_path)
            if not stat.S_ISREG(st.st_mode):
                continue

            file_count += 1
            size_bytes += st.st_size

            lowered = filename.lower()
            if lowered == "pyproject.toml":
                markers.add("pyproject.toml")
            elif fnmatch.fnmatch(lowered, "requirements*.txt"):
                markers.add("requirements*.txt")
            elif lowered == "setup.py":
                markers.add("setup.py")
            elif lowered in _PYTEST_FILENAMES:
                markers.add("pytest_config")

            if lowered.endswith(".py"):
                has_python_file = True

    python_markers = {"pyproject.toml", "requirements*.txt", "setup.py", "pytest_config"}
    detected_language = "python" if (has_python_file or (markers & python_markers)) else "unknown"
    return file_count, size_bytes, sorted(markers), detected_language


async def checkout_repository(
    github_client: CheckoutGitHubClient,
    *,
    installation_id: int,
    owner: str,
    name: str,
    workspace_root: Path,
    repo_max_size_mb: int = 50,
    repo_max_file_count: int = 1000,
    timeout_seconds: float = 120.0,
    unique_id: str | None = None,
    remote_url_override: str | None = None,
    allow_file_protocol: bool = False,
) -> CheckoutReport:
    """Perform a hardened shallow checkout and return metadata without running repo code.

    Note: `remote_url_override` and `allow_file_protocol` exist strictly for local
    bare-repository tests; production callers must leave `allow_file_protocol=False`.
    """
    if installation_id < 1:
        raise ValueError("installation_id must be >= 1")
    safe_owner = _validate_repo_segment(owner, "owner")
    safe_name = _validate_repo_segment(name, "name")
    run_id = unique_id if unique_id is not None else uuid.uuid4().hex

    run_dir, repo_dir = validate_workspace_path(workspace_root, run_id)

    repo_meta = await github_client.get_repository(installation_id, safe_owner, safe_name)
    max_size_kb = repo_max_size_mb * 1024
    if repo_meta.size_kb > max_size_kb:
        raise RepositorySizeLimitError(
            f"Repository size ({repo_meta.size_kb} KB) exceeds limit ({max_size_kb} KB)"
        )

    workspace_root.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=False, exist_ok=False)

    try:
        token = await github_client.get_installation_token(installation_id)
        clone_url = (
            remote_url_override
            if remote_url_override is not None
            else f"https://github.com/{safe_owner}/{safe_name}.git"
        )
        protocol_file_allow = "always" if allow_file_protocol else "never"
        git_env = build_git_env(token)

        await _run_git(
            [
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                f"protocol.file.allow={protocol_file_allow}",
                "clone",
                "--depth",
                "1",
                "--single-branch",
                "--no-tags",
                "--no-recurse-submodules",
                clone_url,
                str(repo_dir),
            ],
            env=git_env,
            timeout_seconds=timeout_seconds,
            token=token,
        )

        _verify_git_config_clean(repo_dir, token)

        file_count, size_bytes, detected_markers, detected_language = _inspect_repo_tree(repo_dir)
        if file_count > repo_max_file_count:
            raise RepositoryFileCountLimitError(
                f"Repository file count ({file_count}) exceeds limit ({repo_max_file_count})"
            )

        commit_sha = await _run_git(
            [
                "-C",
                str(repo_dir),
                "-c",
                "core.hooksPath=/dev/null",
                "rev-parse",
                "HEAD",
            ],
            env=git_env,
            timeout_seconds=min(15.0, timeout_seconds),
            token=token,
        )

        return CheckoutReport(
            commit_sha=commit_sha,
            default_branch=repo_meta.default_branch,
            file_count=file_count,
            size_bytes=size_bytes,
            detected_markers=detected_markers,
            detected_language=detected_language,
            workspace_path=str(repo_dir),
        )
    except Exception:
        cleanup(run_dir, workspace_root=workspace_root)
        raise
