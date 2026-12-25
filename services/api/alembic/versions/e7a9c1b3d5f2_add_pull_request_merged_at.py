"""add_pull_request_merged_at

Revision ID: e7a9c1b3d5f2
Revises: c4e1a9d7b2f0
Create Date: 2026-12-26 02:35:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7a9c1b3d5f2"
down_revision: str | Sequence[str] | None = "c4e1a9d7b2f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable merged_at timestamp to pull_requests."""
    op.add_column(
        "pull_requests",
        sa.Column("merged_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop merged_at column from pull_requests."""
    op.drop_column("pull_requests", "merged_at")
