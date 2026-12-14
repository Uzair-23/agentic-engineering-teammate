"""github_integration_schema

Revision ID: 43c2fa2aaead
Revises: d05d54300df7
Create Date: 2026-12-14 11:02:57.374025

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "43c2fa2aaead"
down_revision: str | Sequence[str] | None = "d05d54300df7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WEBHOOK_DELIVERY_STATUS_VALUES = ("received", "processed", "ignored", "failed")


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    webhook_status_create = postgresql.ENUM(
        *WEBHOOK_DELIVERY_STATUS_VALUES,
        name="webhook_delivery_status",
        create_type=True,
    )
    webhook_status_create.create(bind, checkfirst=True)
    webhook_status_col = postgresql.ENUM(
        *WEBHOOK_DELIVERY_STATUS_VALUES,
        name="webhook_delivery_status",
        create_type=False,
    )

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("delivery_id", sa.String(length=255), nullable=False),
        sa.Column("event", sa.String(length=100), nullable=False),
        sa.Column("action", sa.String(length=100), nullable=True),
        sa.Column("installation_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status",
            webhook_status_col,
            server_default="received",
            nullable=False,
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_deliveries")),
        sa.UniqueConstraint("delivery_id", name=op.f("uq_webhook_deliveries_delivery_id")),
    )
    op.create_index(
        op.f("ix_webhook_deliveries_event"),
        "webhook_deliveries",
        ["event"],
        unique=False,
    )
    op.create_index(
        op.f("ix_webhook_deliveries_installation_id"),
        "webhook_deliveries",
        ["installation_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_webhook_deliveries_status"),
        "webhook_deliveries",
        ["status"],
        unique=False,
    )

    op.add_column(
        "github_installations",
        sa.Column("account_login", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "github_installations",
        sa.Column("account_type", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "github_installations",
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "github_installations",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Add github_repo_id nullable first so existing Phase 1 rows can be backfilled safely.
    op.add_column(
        "repositories",
        sa.Column("github_repo_id", sa.BigInteger(), nullable=True),
    )
    op.execute(
        sa.text(
            """
            WITH numbered AS (
                SELECT id, -ROW_NUMBER() OVER (ORDER BY created_at, id) AS placeholder_id
                FROM repositories
                WHERE github_repo_id IS NULL
            )
            UPDATE repositories AS r
            SET github_repo_id = n.placeholder_id
            FROM numbered AS n
            WHERE r.id = n.id
            """
        )
    )
    op.alter_column("repositories", "github_repo_id", nullable=False)
    op.add_column(
        "repositories",
        sa.Column(
            "default_branch",
            sa.String(length=255),
            server_default=sa.text("'main'"),
            nullable=False,
        ),
    )
    op.add_column(
        "repositories",
        sa.Column("language", sa.String(length=100), nullable=True),
    )
    op.add_column(
        "repositories",
        sa.Column(
            "is_private",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "repositories",
        sa.Column(
            "size_kb",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "repositories",
        sa.Column(
            "archived",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "repositories",
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )
    op.add_column(
        "repositories",
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_repositories_installation_github_repo_id",
        "repositories",
        ["installation_id", "github_repo_id"],
    )

    op.add_column(
        "tasks",
        sa.Column("issue_title", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column("issue_url", sa.String(length=1024), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("tasks", "issue_url")
    op.drop_column("tasks", "issue_title")
    op.drop_constraint(
        "uq_repositories_installation_github_repo_id",
        "repositories",
        type_="unique",
    )
    op.drop_column("repositories", "synced_at")
    op.drop_column("repositories", "is_active")
    op.drop_column("repositories", "archived")
    op.drop_column("repositories", "size_kb")
    op.drop_column("repositories", "is_private")
    op.drop_column("repositories", "language")
    op.drop_column("repositories", "default_branch")
    op.drop_column("repositories", "github_repo_id")
    op.drop_column("github_installations", "deleted_at")
    op.drop_column("github_installations", "suspended_at")
    op.drop_column("github_installations", "account_type")
    op.drop_column("github_installations", "account_login")
    op.drop_index(op.f("ix_webhook_deliveries_status"), table_name="webhook_deliveries")
    op.drop_index(
        op.f("ix_webhook_deliveries_installation_id"),
        table_name="webhook_deliveries",
    )
    op.drop_index(op.f("ix_webhook_deliveries_event"), table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")

    webhook_status_drop = postgresql.ENUM(
        *WEBHOOK_DELIVERY_STATUS_VALUES,
        name="webhook_delivery_status",
        create_type=False,
    )
    webhook_status_drop.drop(op.get_bind(), checkfirst=True)
