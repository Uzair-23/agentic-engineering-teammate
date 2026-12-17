from __future__ import annotations

import pytest

from shared_schemas.command_policy import (
    CommandPolicyError,
    ensure_allowed_command,
    validate_allowed_command,
)


@pytest.mark.parametrize(
    ("command", "expected_exec", "expected_paths"),
    [
        ("ruff check src/app.py", "ruff", ("src/app.py",)),
        (
            "ruff check --no-cache -q src/app.py tests/test_app.py",
            "ruff",
            ("src/app.py", "tests/test_app.py"),
        ),
        ("ruff format --check src/app.py", "ruff", ("src/app.py",)),
        ("python -m compileall src/app.py", "python", ("src/app.py",)),
        (
            "python -m compileall -q src/pkg tests/test_pkg.py",
            "python",
            ("src/pkg", "tests/test_pkg.py"),
        ),
    ],
)
def test_allows_ruff_and_compileall_on_repo_relative_paths(
    command: str,
    expected_exec: str,
    expected_paths: tuple[str, ...],
) -> None:
    res = validate_allowed_command(command)
    assert res.allowed is True
    assert res.executable == expected_exec
    assert res.target_paths == expected_paths


@pytest.mark.parametrize(
    "command",
    [
        "ruff",
        "ruff check",
        "ruff check --fix src/app.py",
        "ruff check --config=/tmp/evil.toml src/app.py",
        "ruff format src/app.py",
        "ruff format --check",
        "ruff check ../etc/passwd",
        "ruff check .git/config",
        "ruff check .env",
        "python -m compileall",
        "python -m compileall /etc",
        "python -m compileall ../outside",
        "python -m http.server 8000",
        "python -c 'import os'",
        "python -m compileall -x evil src/app.py",
    ],
)
def test_rejects_unsafe_ruff_and_python_commands(command: str) -> None:
    res = validate_allowed_command(command)
    assert res.allowed is False
    with pytest.raises(CommandPolicyError):
        ensure_allowed_command(command)
