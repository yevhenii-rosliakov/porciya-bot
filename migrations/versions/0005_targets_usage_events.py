"""activity factors and goal for the daily target; usage events for limits

Revision ID: 0005_targets_usage_events
Revises: 0004_estimated_kcal_height_sex
Create Date: 2026-12-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_targets_usage_events"
down_revision: str | None = "0004_estimated_kcal_height_sex"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("activity_factor_work", sa.Float(), nullable=True))
        batch.add_column(sa.Column("activity_factor_total", sa.Float(), nullable=True))
        batch.add_column(sa.Column("goal", sa.String(8), nullable=True))

    op.create_table(
        "usage_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_usage_user_kind_at", "usage_events", ["user_id", "kind", "created_at"])
    op.create_index("ix_usage_at", "usage_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_usage_at", table_name="usage_events")
    op.drop_index("ix_usage_user_kind_at", table_name="usage_events")
    op.drop_table("usage_events")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("goal")
        batch.drop_column("activity_factor_total")
        batch.drop_column("activity_factor_work")
