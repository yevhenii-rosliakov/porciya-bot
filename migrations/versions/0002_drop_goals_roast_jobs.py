"""drop goals, roast levels and scheduled-job bookkeeping

Revision ID: 0002_drop_goals_roast_jobs
Revises: 0001_initial
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_drop_goals_roast_jobs"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("daily_kcal_goal")
        batch.drop_column("roast_level")
    op.drop_table("job_runs")


def downgrade() -> None:
    op.create_table(
        "job_runs",
        sa.Column("job", sa.String(32), primary_key=True),
        sa.Column("chat_id", sa.BigInteger(), primary_key=True),
        sa.Column("last_sent_date", sa.Date(), nullable=False),
    )
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("roast_level", sa.String(8), nullable=False, server_default="spicy")
        )
        batch.add_column(sa.Column("daily_kcal_goal", sa.Integer(), nullable=True))
