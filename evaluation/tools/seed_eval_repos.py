"""Idempotent GitHub CLI (gh) seeder for private evaluation repositories and issues.

Run locally by the developer using `gh` (user login, never the GitHub App).
Defaults to --dry-run; pass --yes to create repositories, push sources, and open issues.
Never deletes repositories, branches, or issues, and refuses any repo without `agentic-eval-`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parents[1]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _path in (str(_REPO_ROOT), str(_SCHEMAS_ROOT), str(_WORKER_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from evaluation.dataset.schema import DatasetManifest, load_and_validate_dataset  # noqa: E402

REPO_NAME_PREFIX = "agentic-eval-"
_DEFAULT_DATASET_DIR = _REPO_ROOT / "evaluation" / "dataset"
_DEFAULT_LOCAL_MAP_PATH = _REPO_ROOT / "evaluation" / "eval_repos.local.json"
_ISSUE_URL_RE = re.compile(r"/issues/(\d+)\s*$")

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


class SeederError(RuntimeError):
    """Raised when gh CLI seeding fails or violates safety invariants."""


def validate_prefixed_repo_name(repo_name: str) -> str:
    """Enforce that every managed evaluation repository starts with `agentic-eval-`."""
    cleaned = repo_name.strip()
    if not cleaned.startswith(REPO_NAME_PREFIX):
        raise SeederError(
            f"Refusing to touch repository {repo_name!r}: name must start with {REPO_NAME_PREFIX!r}"
        )
    if "/" in cleaned or ".." in cleaned or not cleaned[len(REPO_NAME_PREFIX) :]:
        raise SeederError(f"Invalid repository name: {repo_name!r}")
    return cleaned


def _default_runner(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=check,
    )


def _resolve_gh_owner(runner: CommandRunner, explicit_owner: str | None) -> str:
    if explicit_owner and explicit_owner.strip():
        return explicit_owner.strip()
    res = runner(["gh", "api", "user", "--jq", ".login"])
    if res.returncode != 0 or not res.stdout.strip():
        raise SeederError(
            "Unable to determine GitHub owner via `gh api user --jq .login`. "
            "Ensure `gh auth login` is active or pass --owner."
        )
    return res.stdout.strip().splitlines()[0].strip()


def _push_repo_sources(
    runner: CommandRunner,
    *,
    source_dir: Path,
    full_name: str,
    branch: str = "main",
) -> str:
    """Initialize a temporary git copy and push initial sources without touching the monorepo."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_repo = Path(tmp_dir) / "repo"
        shutil.copytree(source_dir, tmp_repo)

        steps: list[list[str]] = [
            ["git", "init", "-b", branch],
            ["git", "add", "."],
            ["git", "commit", "-m", "chore: seed evaluation fixture"],
            ["git", "remote", "add", "origin", f"https://github.com/{full_name}.git"],
            ["git", "push", "-u", "origin", branch],
        ]
        for cmd in steps:
            proc = runner(cmd, cwd=tmp_repo)
            if proc.returncode != 0:
                raise SeederError(
                    f"Command {' '.join(cmd)} failed for {full_name}: "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )

        sha_proc = runner(["git", "rev-parse", "HEAD"], cwd=tmp_repo)
        if sha_proc.returncode != 0 or not sha_proc.stdout.strip():
            raise SeederError(f"Failed to read pushed commit SHA for {full_name}")
        return sha_proc.stdout.strip().splitlines()[0].strip()


def _get_remote_branch_sha(
    runner: CommandRunner,
    *,
    full_name: str,
    branch: str,
) -> str | None:
    proc = runner(["gh", "api", f"repos/{full_name}/git/ref/heads/{branch}", "--jq", ".object.sha"])
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip().splitlines()[0].strip()
    return sha if len(sha) == 40 else None


def _list_existing_issues(runner: CommandRunner, *, full_name: str) -> dict[str, int]:
    proc = runner(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            full_name,
            "--state",
            "all",
            "--limit",
            "500",
            "--json",
            "number,title",
        ]
    )
    if proc.returncode != 0:
        raise SeederError(
            f"Failed to list issues for {full_name}: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    raw = json.loads(proc.stdout or "[]")
    mapping: dict[str, int] = {}
    for item in raw:
        if (
            isinstance(item, dict)
            and isinstance(item.get("title"), str)
            and isinstance(item.get("number"), int)
        ):
            mapping[item["title"]] = item["number"]
    return mapping


def _create_issue(
    runner: CommandRunner,
    *,
    full_name: str,
    title: str,
    body: str,
) -> int:
    proc = runner(
        [
            "gh",
            "issue",
            "create",
            "--repo",
            full_name,
            "--title",
            title,
            "--body",
            body,
        ]
    )
    if proc.returncode != 0:
        raise SeederError(
            f"Failed to create issue {title!r} on {full_name}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    out = proc.stdout.strip()
    match = _ISSUE_URL_RE.search(out)
    if not match:
        raise SeederError(f"Could not parse created issue number from gh output: {out!r}")
    return int(match.group(1))


def seed_evaluation_repos(
    *,
    dataset_dir: Path = _DEFAULT_DATASET_DIR,
    output_path: Path = _DEFAULT_LOCAL_MAP_PATH,
    owner: str | None = None,
    yes: bool = False,
    runner: CommandRunner = _default_runner,
) -> dict[str, Any]:
    """Seed private `agentic-eval-<repo_key>` repositories and issues idempotently.

    When `yes=False` (default --dry-run), performs no mutating `gh` or `git` calls
    and does not write `output_path`.
    """
    manifest: DatasetManifest = load_and_validate_dataset(dataset_dir)
    resolved_owner = _resolve_gh_owner(runner, owner)
    dry_run = not yes

    registry: dict[str, Any] = {
        "dataset": manifest.dataset,
        "owner": resolved_owner,
        "dry_run": dry_run,
        "repos": {},
    }

    for repo_key in sorted(manifest.repos.keys()):
        repo_name = validate_prefixed_repo_name(f"{REPO_NAME_PREFIX}{repo_key}")
        full_name = f"{resolved_owner}/{repo_name}"
        source_dir = dataset_dir / "repos" / repo_key

        view_proc = runner(["gh", "repo", "view", full_name, "--json", "name,defaultBranchRef"])
        repo_exists = view_proc.returncode == 0
        default_branch = "main"
        base_sha: str | None = None

        if repo_exists:
            try:
                view_data = json.loads(view_proc.stdout or "{}")
                ref = view_data.get("defaultBranchRef")
                if isinstance(ref, dict) and isinstance(ref.get("name"), str):
                    default_branch = ref["name"]
            except ValueError:
                pass
            base_sha = _get_remote_branch_sha(runner, full_name=full_name, branch=default_branch)
            if base_sha is None and not dry_run:
                base_sha = _push_repo_sources(
                    runner, source_dir=source_dir, full_name=full_name, branch=default_branch
                )
        elif not dry_run:
            create_proc = runner(["gh", "repo", "create", full_name, "--private"])
            if create_proc.returncode != 0:
                raise SeederError(
                    f"Failed to create private repository {full_name}: "
                    f"{create_proc.stderr.strip() or create_proc.stdout.strip()}"
                )
            base_sha = _push_repo_sources(
                runner, source_dir=source_dir, full_name=full_name, branch=default_branch
            )

        existing_issues = _list_existing_issues(runner, full_name=full_name) if repo_exists else {}
        issue_numbers: dict[str, int | None] = {}
        repo_cases = [c for c in manifest.cases if c.repo_key == repo_key]

        for case in repo_cases:
            existing_num = existing_issues.get(case.issue.title)
            if existing_num is not None:
                issue_numbers[case.id] = existing_num
            elif dry_run:
                issue_numbers[case.id] = None
            else:
                issue_numbers[case.id] = _create_issue(
                    runner,
                    full_name=full_name,
                    title=case.issue.title,
                    body=case.issue.body,
                )

        registry["repos"][repo_key] = {
            "owner": resolved_owner,
            "name": repo_name,
            "full_name": full_name,
            "default_branch": default_branch,
            "base_sha": base_sha,
            "existed": repo_exists,
            "issues": issue_numbers,
        }

    if not dry_run:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")

    return registry


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed private agentic-eval-* GitHub repositories and issues via gh CLI."
    )
    parser.add_argument(
        "--dataset-dir",
        type=Path,
        default=_DEFAULT_DATASET_DIR,
        help="Path to evaluation/dataset directory.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=_DEFAULT_LOCAL_MAP_PATH,
        help="Path to gitignored eval_repos.local.json output file.",
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="GitHub owner/org (defaults to authenticated `gh api user --jq .login`).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Actually create private repos, push sources, and open issues (default: dry-run).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    result = seed_evaluation_repos(
        dataset_dir=args.dataset_dir,
        output_path=args.output,
        owner=args.owner,
        yes=bool(args.yes),
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
