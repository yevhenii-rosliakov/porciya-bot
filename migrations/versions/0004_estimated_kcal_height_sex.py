"""photo estimate of a meal's kcal; height and sex in the profile; workouts

Revision ID: 0004_estimated_kcal_height_sex
Revises: 0003_profile_weights_announcements
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_estimated_kcal_height_sex"
down_revision: str | None = "0003_profile_weights_announcements"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("meals") as batch:
        batch.add_column(sa.Column("estimated_kcal", sa.Integer(), nullable=True))
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("height_cm", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("sex", sa.String(8), nullable=True))
    with op.batch_alter_table("daily_summaries") as batch:
        batch.add_column(sa.Column("burned_kcal", sa.Integer(), nullable=False, server_default="0"))

    op.create_table(
        "activities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("source_message_ids", sa.String(256), nullable=False),
        sa.Column("reply_message_id", sa.BigInteger(), nullable=True),
        sa.Column("done_at", sa.DateTime(), nullable=False),
        sa.Column("description", sa.String(256), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("kcal_burned", sa.Integer(), nullable=False),
    )
    op.create_index("ix_activities_user_done", "activities", ["user_id", "done_at"])


def downgrade() -> None:
    op.drop_index("ix_activities_user_done", table_name="activities")
    op.drop_table("activities")
    with op.batch_alter_table("daily_summaries") as batch:
        batch.drop_column("burned_kcal")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("sex")
        batch.drop_column("height_cm")
    with op.batch_alter_table("meals") as batch:
        batch.drop_column("estimated_kcal")
