"""when a day summary was recorded

Revision ID: 0007_tracking_fixes
Revises: 0006_nutrition_fields
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_tracking_fixes"
down_revision: str | None = "0006_nutrition_fields"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("daily_summaries") as batch:
        # NULL for existing rows: they keep overriding the whole day.
        batch.add_column(sa.Column("recorded_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("daily_summaries") as batch:
        batch.drop_column("recorded_at")
