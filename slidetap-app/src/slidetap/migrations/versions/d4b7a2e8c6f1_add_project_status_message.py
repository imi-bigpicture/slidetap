"""add project status message

Adds `status_message` to project: why an export of the project failed or was
refused, for the user. Empty until one does.

Revision ID: d4b7a2e8c6f1
Revises: c3a9e5f1d7b2
Create Date: 2026-12-02 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4b7a2e8c6f1"
down_revision: str | None = "c3a9e5f1d7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project", sa.Column("status_message", sa.String(length=512), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("project", "status_message")
