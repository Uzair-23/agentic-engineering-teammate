"""pull_requests_and_final_review

Revision ID: c4e1a9d7b2f0
Revises: 9b4f2e8a1c3d
Create Date: 2026-12-26 02:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e1a9d7b2f0"
down_revision: str | Sequence[str] | None = "9b4f2e8a1c3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create pull_requests table and reconcile approvals for final_review gates."""
    op.create_table(
        "pull_requests",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("task_id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("branch_name", sa.String(length=255), nullable=False),
        sa.Column("base_sha", sa.String(length=40), nullable=False),
        sa.Column("base_branch", sa.String(length=255), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=True),
        sa.Column("tree_sha", sa.String(length=40), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_node_id", sa.String(length=255), nullable=True),
        sa.Column("pr_url", sa.String(length=1024), nullable=True),
        sa.Column("pr_state", sa.String(length=16), nullable=True),
        sa.Column(
            "publish_state",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("failure_reason", sa.String(length=100), nullable=True),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "head_modified_externally",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "pr_state IS NULL OR pr_state IN ('draft', 'open', 'closed', 'merged')",
            name=op.f("ck_pull_requests_pr_state_valid"),
        ),
        sa.CheckConstraint(
            "publish_state IN ('PENDING', 'COMMIT_CREATED', 'BRANCH_CREATED', "
            "'PR_CREATED', 'FAILED')",
            name=op.f("ck_pull_requests_publish_state_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_pull_requests_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["task_runs.id"],
            name=op.f("fk_pull_requests_run_id_task_runs"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name=op.f("fk_pull_requests_task_id_tasks"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pull_requests")),
        sa.UniqueConstraint("task_id", name=op.f("uq_pull_requests_task_id")),
    )
    op.create_index(
        op.f("ix_pull_requests_repository_id"),
        "pull_requests",
        ["repository_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_pull_requests_run_id"),
        "pull_requests",
        ["run_id"],
        unique=False,
    )

    op.add_column("approvals", sa.Column("diff_artifact_id", sa.UUID(), nullable=True))
    op.add_column("approvals", sa.Column("verification_artifact_id", sa.UUID(), nullable=True))
    op.add_column("approvals", sa.Column("diff_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "approvals",
        sa.Column("verification_result_hash", sa.String(length=64), nullable=True),
    )
    op.add_column("approvals", sa.Column("base_sha", sa.String(length=40), nullable=True))
    op.create_foreign_key(
        op.f("fk_approvals_diff_artifact_id_artifacts"),
        "approvals",
        "artifacts",
        ["diff_artifact_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        op.f("fk_approvals_verification_artifact_id_artifacts"),
        "approvals",
        "artifacts",
        ["verification_artifact_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        op.f("ix_approvals_diff_artifact_id"),
        "approvals",
        ["diff_artifact_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_approvals_verification_artifact_id"),
        "approvals",
        ["verification_artifact_id"],
        unique=False,
    )


def downgrade() -> None:
    """Revert pull_requests table and approvals final_review columns."""
    op.drop_index(op.f("ix_approvals_verification_artifact_id"), table_name="approvals")
    op.drop_index(op.f("ix_approvals_diff_artifact_id"), table_name="approvals")
    op.drop_constraint(
        op.f("fk_approvals_verification_artifact_id_artifacts"),
        "approvals",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_approvals_diff_artifact_id_artifacts"),
        "approvals",
        type_="foreignkey",
    )
    op.drop_column("approvals", "base_sha")
    op.drop_column("approvals", "verification_result_hash")
    op.drop_column("approvals", "diff_hash")
    op.drop_column("approvals", "verification_artifact_id")
    op.drop_column("approvals", "diff_artifact_id")

    op.drop_index(op.f("ix_pull_requests_run_id"), table_name="pull_requests")
    op.drop_index(op.f("ix_pull_requests_repository_id"), table_name="pull_requests")
    op.drop_table("pull_requests")
