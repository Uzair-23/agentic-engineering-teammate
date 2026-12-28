"""Add TaskRun heartbeat/timeout columns and dead_letters table.

Revision ID: g2h3i4j5k6l7
Revises: f1b2c3d4e5a6
Create Date: 2026-12-29 02:20:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "g2h3i4j5k6l7"
down_revision: str | None = "f1b2c3d4e5a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "task_runs",
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "task_runs",
        sa.Column(
            "stuck_recovery_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "task_runs",
        sa.Column(
            "active_execution_seconds",
            sa.Float(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "task_runs",
        sa.Column("last_resumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        op.f("ix_task_runs_heartbeat_at"),
        "task_runs",
        ["heartbeat_at"],
        unique=False,
    )

    op.create_table(
        "dead_letters",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("task_name", sa.String(length=128), nullable=False),
        sa.Column("task_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("celery_task_id", sa.String(length=128), nullable=True),
        sa.Column("error_summary", sa.String(length=500), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["run_id"], ["task_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_dead_letters_task_name"),
        "dead_letters",
        ["task_name"],
        unique=False,
    )
    op.create_index(
        op.f("ix_dead_letters_task_id"),
        "dead_letters",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_dead_letters_run_id"),
        "dead_letters",
        ["run_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_dead_letters_run_id"), table_name="dead_letters")
    op.drop_index(op.f("ix_dead_letters_task_id"), table_name="dead_letters")
    op.drop_index(op.f("ix_dead_letters_task_name"), table_name="dead_letters")
    op.drop_table("dead_letters")

    op.drop_index(op.f("ix_task_runs_heartbeat_at"), table_name="task_runs")
    op.drop_column("task_runs", "last_resumed_at")
    op.drop_column("task_runs", "active_execution_seconds")
    op.drop_column("task_runs", "stuck_recovery_count")
    op.drop_column("task_runs", "heartbeat_at")
