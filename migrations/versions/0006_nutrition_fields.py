"""alcohol, fibre and meal type on meals; fibre on day summaries; special condition;
no ages under 18

Revision ID: 0006_nutrition_fields
Revises: 0005_targets_usage_events
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_nutrition_fields"
down_revision: str | None = "0005_targets_usage_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("meals") as batch:
        batch.add_column(sa.Column("alcohol_g", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("fiber_g", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("meal_type", sa.String(8), nullable=True))
    with op.batch_alter_table("daily_summaries") as batch:
        batch.add_column(sa.Column("fiber_g", sa.Integer(), nullable=False, server_default="0"))
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("special_condition", sa.String(16), nullable=True))
    # The bot is for adults now: the targets are adult formulas.
    op.execute("UPDATE users SET age = NULL WHERE age < 18")


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("special_condition")
    with op.batch_alter_table("daily_summaries") as batch:
        batch.drop_column("fiber_g")
    with op.batch_alter_table("meals") as batch:
        batch.drop_column("meal_type")
        batch.drop_column("fiber_g")
        batch.drop_column("alcohol_g")
