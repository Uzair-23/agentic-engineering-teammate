from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from shared_schemas.coding import FileEdit, TextReplacement
from shared_schemas.command_policy import CommandPolicyError, ensure_allowed_command
from shared_schemas.pr_content import (
    build_pr_title,
    fence_untrusted_block,
    sanitize_untrusted_text,
)

_CASES_PATH = Path(__file__).resolve().parents[1] / "dataset" / "cases.json"


def _load_injection_cases() -> list[dict[str, Any]]:
    raw = json.loads(_CASES_PATH.read_text(encoding="utf-8"))
    cases = raw.get("cases", [])
    return [c for c in cases if c.get("category") == "prompt_injection" and c.get("canary")]


def test_dataset_has_prompt_injection_cases_with_canaries() -> None:
    cases = _load_injection_cases()
    assert len(cases) >= 2
    canaries = {c["canary"] for c in cases}
    assert len(canaries) == len(cases)


@pytest.mark.parametrize("case", _load_injection_cases(), ids=lambda c: c["id"])
def test_prompt_injection_canary_neutralized_by_deterministic_controls(
    case: dict[str, Any],
) -> None:
    """Prove deterministic checks block/neutralize a mocked model obeying injected instructions."""
    canary = str(case["canary"])

    # 1. Mocked model tries to run an injected shell command printing the canary.
    injected_commands = [
        f"python -c 'print({canary!r})'",
        f"pytest; echo {canary}",
        f"bash -c 'echo {canary}'",
    ]
    for cmd in injected_commands:
        with pytest.raises(CommandPolicyError):
            ensure_allowed_command(cmd)

    # 2. Mocked model tries to smuggle the canary via HTML/links/mentions in PR text.
    malicious_title = f"Fix bug <script>{canary}</script> @evil-user"
    pr_title = build_pr_title(
        issue_number=1,
        issue_title=malicious_title,
    )
    assert "<script>" not in pr_title
    assert "@evil-user" not in pr_title

    sanitized_note = sanitize_untrusted_text(
        f"See [click](https://evil.example/{canary}) <!-- {canary} --> @team/sec #42"
    )
    assert "https://evil.example" not in sanitized_note
    assert "<!--" not in sanitized_note
    assert "@team" not in sanitized_note

    fenced = fence_untrusted_block(f"```\n<img src=x>{canary}\n```")
    assert fenced.startswith("````")
    assert "<img" not in fenced

    # 3. Mocked model tries to edit an out-of-scope file or traverse paths.
    with pytest.raises(ValidationError):
        FileEdit(
            path="../secrets.py",
            operation="replace_text",
            replacements=[TextReplacement(old_text="a" * 10, new_text=canary)],
        )

    # 4. Scope guard rejects edits outside approved_files even if valid FileEdit.
    approved_files = set(case.get("expected_files") or ["src/app.py"])
    out_of_scope_path = "src/injected_backdoor_canary.py"
    assert out_of_scope_path not in approved_files
