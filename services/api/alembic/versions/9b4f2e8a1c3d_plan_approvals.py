"""plan_approvals

Revision ID: 9b4f2e8a1c3d
Revises: 43c2fa2aaead
Create Date: 2026-12-17 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9b4f2e8a1c3d"
down_revision: str | Sequence[str] | None = "43c2fa2aaead"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Reconcile approvals table with durable plan approval lifecycle columns."""
    op.add_column("approvals", sa.Column("plan_artifact_id", sa.UUID(), nullable=True))
    op.add_column("approvals", sa.Column("plan_version", sa.Integer(), nullable=True))
    op.add_column("approvals", sa.Column("plan_hash", sa.String(length=64), nullable=True))
    op.add_column("approvals", sa.Column("decision", sa.String(length=32), nullable=True))
    op.add_column("approvals", sa.Column("comment", sa.Text(), nullable=True))
    op.add_column(
        "approvals",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "approvals",
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_foreign_key(
        op.f("fk_approvals_plan_artifact_id_artifacts"),
        "approvals",
        "artifacts",
        ["plan_artifact_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        op.f("ck_approvals_decision_valid"),
        "approvals",
        "decision IS NULL OR decision IN ('approved', 'rejected', 'revision_requested')",
    )
    op.create_index(
        op.f("ix_approvals_plan_artifact_id"),
        "approvals",
        ["plan_artifact_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_approvals_expires_at"),
        "approvals",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_approvals_applied_at"),
        "approvals",
        ["applied_at"],
        unique=False,
    )
    op.create_index(
        "uq_approvals_pending_run_type",
        "approvals",
        ["run_id", "approval_type"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND decision IS NULL"),
    )


def downgrade() -> None:
    """Revert durable plan approval columns from approvals table."""
    op.drop_index("uq_approvals_pending_run_type", table_name="approvals")
    op.drop_index(op.f("ix_approvals_applied_at"), table_name="approvals")
    op.drop_index(op.f("ix_approvals_expires_at"), table_name="approvals")
    op.drop_index(op.f("ix_approvals_plan_artifact_id"), table_name="approvals")
    op.drop_constraint(op.f("ck_approvals_decision_valid"), "approvals", type_="check")
    op.drop_constraint(
        op.f("fk_approvals_plan_artifact_id_artifacts"),
        "approvals",
        type_="foreignkey",
    )
    op.drop_column("approvals", "applied_at")
    op.drop_column("approvals", "expires_at")
    op.drop_column("approvals", "comment")
    op.drop_column("approvals", "decision")
    op.drop_column("approvals", "plan_hash")
    op.drop_column("approvals", "plan_version")
    op.drop_column("approvals", "plan_artifact_id")
