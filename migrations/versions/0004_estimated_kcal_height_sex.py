"""photo estimate of a meal's kcal; height and sex in the user profile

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


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_column("sex")
        batch.drop_column("height_cm")
    with op.batch_alter_table("meals") as batch:
        batch.drop_column("estimated_kcal")
