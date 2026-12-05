"""0029: hidden_listings — buy-search suppressions, kept for 90 days.

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-27 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "hidden_listings",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("marketplace_key", sa.String(length=50), nullable=False),
        sa.Column("listing_id", sa.String(length=255), nullable=False),
        sa.Column("external_url", sa.String(length=1024), nullable=False),
        sa.Column("title", sa.Text(), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "marketplace_key",
            "listing_id",
            name="uq_hidden_listings_mp_listing",
        ),
    )
    op.create_index(
        "idx_hidden_listings_created_at",
        "hidden_listings",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_hidden_listings_created_at", table_name="hidden_listings")
    op.drop_table("hidden_listings")
