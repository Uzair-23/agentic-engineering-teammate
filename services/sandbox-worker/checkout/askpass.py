from __future__ import annotations

import os
from pathlib import Path

_ASKPASS_SCRIPT = Path(__file__).resolve().with_name("git_askpass.py")


def get_askpass_path() -> Path:
    """Return the path to the GIT_ASKPASS helper script."""
    if not _ASKPASS_SCRIPT.is_file():
        raise FileNotFoundError("GIT_ASKPASS helper script is missing")
    return _ASKPASS_SCRIPT


def build_git_env(token: str) -> dict[str, str]:
    """Construct a minimal, secret-isolated environment for git subprocesses."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_ASKPASS": str(get_askpass_path()),
        "GITHUB_CLONE_TOKEN": token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    # Preserve Windows OS root variables when running tests on Windows hosts.
    for key in ("SYSTEMROOT", "WINDIR"):
        val = os.environ.get(key)
        if val:
            env[key] = val
    return env
