"""user profile, weight history, per-chat changelog announcements

Revision ID: 0003_profile_weights_announcements
Revises: 0002_drop_goals_roast_jobs
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_profile_weights_announcements"
down_revision: str | None = "0002_drop_goals_roast_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("age", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("activity", sa.String(500), nullable=True))
        batch.add_column(sa.Column("about", sa.String(500), nullable=True))

    op.create_table(
        "weights",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kg", sa.Float(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_weights_user_recorded", "weights", ["user_id", "recorded_at"])

    op.create_table(
        "chat_announcements",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("announced_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("chat_announcements")
    op.drop_index("ix_weights_user_recorded", table_name="weights")
    op.drop_table("weights")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("about")
        batch.drop_column("activity")
        batch.drop_column("age")
