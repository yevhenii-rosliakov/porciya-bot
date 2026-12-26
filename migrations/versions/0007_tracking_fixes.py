"""when entries were logged; a day summary's messages; scheduled posts; user timezone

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
        # Unknown for existing rows: /undo can't find those.
        batch.add_column(sa.Column("chat_id", sa.BigInteger(), nullable=True))
        batch.add_column(
            sa.Column("source_message_ids", sa.String(256), nullable=False, server_default="")
        )
        batch.add_column(sa.Column("reply_message_id", sa.BigInteger(), nullable=True))
    for table in ("meals", "activities"):
        with op.batch_alter_table(table) as batch:
            # NULL for existing rows: they were logged when they were eaten or done.
            batch.add_column(sa.Column("logged_at", sa.DateTime(), nullable=True))
    with op.batch_alter_table("users") as batch:
        batch.add_column(
            sa.Column("reminders", sa.Boolean(), nullable=False, server_default=sa.text("1"))
        )
        batch.add_column(sa.Column("timezone", sa.String(64), nullable=True))
    op.create_table(
        "scheduled_posts",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("handled_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("scheduled_posts")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("timezone")
        batch.drop_column("reminders")
    for table in ("activities", "meals"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("logged_at")
    with op.batch_alter_table("daily_summaries") as batch:
        batch.drop_column("reply_message_id")
        batch.drop_column("source_message_ids")
        batch.drop_column("chat_id")
        batch.drop_column("recorded_at")
