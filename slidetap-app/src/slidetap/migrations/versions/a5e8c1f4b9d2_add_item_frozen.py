"""add item frozen

Adds `frozen` to item: the item was out of the project when its batch started
processing images, and stays out and locked. False for every item already
stored, since such items were deleted until now.

Revision ID: a5e8c1f4b9d2
Revises: a7d3f1c9e5b2
Create Date: 2026-12-22 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5e8c1f4b9d2"
down_revision: str | None = "a7d3f1c9e5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "item",
        sa.Column("frozen", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("item", "frozen")
