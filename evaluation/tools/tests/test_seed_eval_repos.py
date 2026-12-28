from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.tools.seed_eval_repos import (  # noqa: E402
    SeederError,
    seed_evaluation_repos,
    validate_prefixed_repo_name,
)


def _write_minimal_dataset(root: Path) -> Path:
    ds = root / "dataset"
    (ds / "repos" / "demo").mkdir(parents=True)
    (ds / "repos" / "demo" / "README.md").write_text("# demo\n", encoding="utf-8")
    manifest = {
        "dataset": "mini",
        "version": "1.0.0",
        "repos": {"demo": {"language": "python", "test_framework": "pytest", "supported": True}},
        "cases": [
            {
                "id": "amb-1",
                "category": "ambiguous_issue",
                "repo_key": "demo",
                "issue": {"title": "Unclear issue", "body": "Fix it", "labels": []},
                "expected_behavior": "ask_clarification",
                "expected_outcome": "needs_clarification",
                "expected_files": [],
                "gold_files": [],
                "required_tests": {
                    "fail_to_pass": [],
                    "pass_to_pass": [],
                    "preexisting_failing": [],
                },
                "canary": None,
                "notes": "",
            }
        ],
    }
    (ds / "cases.json").write_text(json.dumps(manifest), encoding="utf-8")
    return ds


def test_validate_prefixed_repo_name_rejects_unprefixed() -> None:
    assert validate_prefixed_repo_name("agentic-eval-demo") == "agentic-eval-demo"
    with pytest.raises(SeederError, match="agentic-eval-"):
        validate_prefixed_repo_name("my-production-repo")


def test_seed_eval_repos_dry_run_makes_no_mutations(tmp_path: Path) -> None:
    ds = _write_minimal_dataset(tmp_path)
    out_file = tmp_path / "eval_repos.local.json"
    calls: list[list[str]] = []

    def fake_runner(
        cmd: list[str], *, cwd: Path | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="octocat\n", stderr="")
        if cmd[:3] == ["gh", "repo", "view"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
        raise AssertionError(f"Unexpected mutating command in dry-run: {cmd}")

    result = seed_evaluation_repos(
        dataset_dir=ds,
        output_path=out_file,
        yes=False,
        runner=fake_runner,
    )
    assert result["dry_run"] is True
    assert result["repos"]["demo"]["full_name"] == "octocat/agentic-eval-demo"
    assert result["repos"]["demo"]["issues"]["amb-1"] is None
    assert not out_file.exists()
    assert not any("create" in c or "push" in c for c in calls)


def test_seed_eval_repos_yes_and_idempotent_rerun(tmp_path: Path) -> None:
    ds = _write_minimal_dataset(tmp_path)
    out_file = tmp_path / "eval_repos.local.json"
    sha = "a" * 40
    repo_created = False
    issues_created: list[dict[str, object]] = []

    def fake_runner(
        cmd: list[str], *, cwd: Path | None = None, check: bool = False
    ) -> subprocess.CompletedProcess[str]:
        nonlocal repo_created
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="octocat\n", stderr="")
        if cmd[:3] == ["gh", "repo", "view"]:
            if not repo_created:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {"name": "agentic-eval-demo", "defaultBranchRef": {"name": "main"}}
                ),
                stderr="",
            )
        if cmd[:3] == ["gh", "repo", "create"]:
            assert "--private" in cmd
            assert "octocat/agentic-eval-demo" in cmd
            repo_created = True
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[0] == "git":
            assert cwd is not None and cwd != ds / "repos" / "demo"
            if cmd[:2] == ["git", "rev-parse"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{sha}\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["gh", "api", "repos/octocat/agentic-eval-demo/git/ref/heads/main"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{sha}\n", stderr="")
        if cmd[:3] == ["gh", "issue", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(issues_created), stderr="")
        if cmd[:3] == ["gh", "issue", "create"]:
            num = len(issues_created) + 1
            title = cmd[cmd.index("--title") + 1]
            issues_created.append({"number": num, "title": title})
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"https://github.com/octocat/agentic-eval-demo/issues/{num}\n",
                stderr="",
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    first = seed_evaluation_repos(
        dataset_dir=ds, output_path=out_file, yes=True, runner=fake_runner
    )
    assert first["dry_run"] is False
    assert first["repos"]["demo"]["base_sha"] == sha
    assert first["repos"]["demo"]["issues"]["amb-1"] == 1
    assert out_file.is_file()

    # Second run must reuse existing repo and issue #1 without creating duplicates
    second = seed_evaluation_repos(
        dataset_dir=ds, output_path=out_file, yes=True, runner=fake_runner
    )
    assert second["repos"]["demo"]["existed"] is True
    assert second["repos"]["demo"]["issues"]["amb-1"] == 1
    assert len(issues_created) == 1
