"""One-shot container entrypoint that fetches an exact base_sha at depth 1 into /workspace.

Uses only the Python standard library so the one-shot checkout image remains minimal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CREDENTIAL_URL_RE = re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")
_DEFAULT_ASKPASS = Path(__file__).resolve().with_name("git_askpass.py")


def _validate_segment(value: str, label: str) -> str:
    stripped = value.strip()
    if not stripped or stripped in {".", ".."} or not _SAFE_SEGMENT_RE.fullmatch(stripped):
        raise ValueError(f"Invalid {label}: {value!r}")
    return stripped


def _validate_sha(value: str) -> str:
    normalized = value.strip().lower()
    if not _SHA_RE.fullmatch(normalized):
        raise ValueError("base_sha must be a 40-character lowercase hex SHA")
    return normalized


def _redact(text: str, token: str) -> str:
    if token:
        return text.replace(token, "[REDACTED]")
    return text


def _build_git_env(token: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_ASKPASS": str(_DEFAULT_ASKPASS),
        "GITHUB_CLONE_TOKEN": token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    for key in ("SYSTEMROOT", "WINDIR"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env


def _run_git(
    args: list[str],
    *,
    env: dict[str, str],
    timeout_seconds: float,
    token: str,
) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args]
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git command timed out after {timeout_seconds:.1f}s") from exc

    if proc.returncode != 0:
        err = _redact(proc.stderr.strip(), token)
        raise RuntimeError(f"git failed with exit code {proc.returncode}: {err or 'no stderr'}")
    return proc.stdout.strip()


def _verify_git_config_clean(workspace: Path, token: str) -> None:
    config_path = workspace / ".git" / "config"
    if not config_path.is_file():
        raise RuntimeError("Checked-out repository is missing .git/config")
    content = config_path.read_text(encoding="utf-8", errors="replace")
    if token and token in content:
        raise RuntimeError("Installation token leaked into .git/config")
    if "x-access-token" in content or _CREDENTIAL_URL_RE.search(content):
        raise RuntimeError("Embedded credentials detected in .git/config")


def _count_workspace_files(workspace: Path) -> tuple[int, int]:
    file_count = 0
    size_bytes = 0
    for current_root, dirnames, filenames in os.walk(workspace, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        root_path = Path(current_root)
        for filename in filenames:
            try:
                st = os.lstat(root_path / filename)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                file_count += 1
                size_bytes += st.st_size
    return file_count, size_bytes


def perform_oneshot_checkout(
    *,
    owner: str,
    name: str,
    base_sha: str,
    workspace: Path,
    max_files: int,
    max_size_mb: int,
    timeout_seconds: float,
    token: str,
    remote_url_override: str | None = None,
    allow_file_protocol: bool = False,
) -> dict[str, object]:
    safe_owner = _validate_segment(owner, "owner")
    safe_name = _validate_segment(name, "name")
    safe_sha = _validate_sha(base_sha)
    if not token:
        raise RuntimeError("GITHUB_CLONE_TOKEN environment variable is required")

    workspace.mkdir(parents=True, exist_ok=True)
    remote_url = (
        remote_url_override
        if remote_url_override is not None
        else f"https://github.com/{safe_owner}/{safe_name}.git"
    )
    protocol_allow = "always" if allow_file_protocol else "never"
    env = _build_git_env(token)

    _run_git(["init", str(workspace)], env=env, timeout_seconds=timeout_seconds, token=token)
    _run_git(
        ["-C", str(workspace), "remote", "add", "origin", remote_url],
        env=env,
        timeout_seconds=timeout_seconds,
        token=token,
    )
    _run_git(
        [
            "-C",
            str(workspace),
            "-c",
            f"protocol.file.allow={protocol_allow}",
            "fetch",
            "--depth",
            "1",
            "--no-tags",
            "origin",
            safe_sha,
        ],
        env=env,
        timeout_seconds=timeout_seconds,
        token=token,
    )
    _run_git(
        ["-C", str(workspace), "checkout", "--detach", "FETCH_HEAD"],
        env=env,
        timeout_seconds=timeout_seconds,
        token=token,
    )

    resolved_sha = _run_git(
        ["-C", str(workspace), "rev-parse", "HEAD"],
        env=env,
        timeout_seconds=min(15.0, timeout_seconds),
        token=token,
    ).lower()
    if resolved_sha != safe_sha:
        raise RuntimeError(f"HEAD {resolved_sha} does not match requested base_sha {safe_sha}")

    _verify_git_config_clean(workspace, token)

    file_count, size_bytes = _count_workspace_files(workspace)
    if file_count > max_files:
        raise RuntimeError(f"Repository file count ({file_count}) exceeds limit ({max_files})")
    max_bytes = max_size_mb * 1024 * 1024
    if size_bytes > max_bytes:
        raise RuntimeError(
            f"Repository working tree size ({size_bytes} bytes) exceeds limit ({max_bytes} bytes)"
        )

    return {
        "commit_sha": resolved_sha,
        "file_count": file_count,
        "size_bytes": size_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m checkout.oneshot")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--workspace", default="/workspace")
    parser.add_argument("--max-files", type=int, default=1000)
    parser.add_argument("--max-size-mb", type=int, default=50)
    parser.add_argument("--timeout-seconds", type=float, default=120.0)
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_CLONE_TOKEN", "")
    try:
        result = perform_oneshot_checkout(
            owner=args.owner,
            name=args.name,
            base_sha=args.base_sha,
            workspace=Path(args.workspace),
            max_files=args.max_files,
            max_size_mb=args.max_size_mb,
            timeout_seconds=args.timeout_seconds,
            token=token,
        )
    except Exception as exc:
        msg = _redact(str(exc), token)
        sys.stderr.write(json.dumps({"error": type(exc).__name__, "message": msg}) + "\n")
        return 1

    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
