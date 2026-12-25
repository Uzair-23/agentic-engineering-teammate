from __future__ import annotations

import importlib.util
from pathlib import Path

from app.models import Approval, PullRequest


def test_pull_request_model_has_expected_columns_constraints_and_no_tokens() -> None:
    cols = set(PullRequest.__table__.columns.keys())
    expected = {
        "id",
        "task_id",
        "run_id",
        "repository_id",
        "branch_name",
        "base_sha",
        "base_branch",
        "commit_sha",
        "tree_sha",
        "pr_number",
        "pr_node_id",
        "pr_url",
        "pr_state",
        "publish_state",
        "failure_reason",
        "last_error",
        "attempts",
        "head_modified_externally",
        "created_at",
        "updated_at",
    }
    assert expected.issubset(cols)
    assert all("token" not in col.lower() for col in cols)
    assert PullRequest.__table__.c.task_id.unique is True

    pr_instance = PullRequest(
        task_id="00000000-0000-0000-0000-000000000001",
        run_id="00000000-0000-0000-0000-000000000002",
        repository_id="00000000-0000-0000-0000-000000000003",
        branch_name="agent/fix-1",
        base_sha="a" * 40,
        base_branch="main",
        last_error="x" * 700,
    )
    assert pr_instance.last_error == "x" * 500


def test_approval_model_has_final_review_binding_columns() -> None:
    cols = set(Approval.__table__.columns.keys())
    assert {
        "diff_artifact_id",
        "verification_artifact_id",
        "diff_hash",
        "verification_result_hash",
        "base_sha",
    }.issubset(cols)


def test_pull_requests_migration_revises_plan_approvals() -> None:
    mig_path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "c4e1a9d7b2f0_pull_requests_and_final_review.py"
    )
    assert mig_path.is_file()
    spec = importlib.util.spec_from_file_location("mig_pr", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "c4e1a9d7b2f0"
    assert mod.down_revision == "9b4f2e8a1c3d"
