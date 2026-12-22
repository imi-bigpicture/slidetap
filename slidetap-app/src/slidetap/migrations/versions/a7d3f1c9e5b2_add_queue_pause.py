"""add queue pause, and a queue for storing

Adds `queue_pause`: the queues whose workers take no new jobs, and until when.

Storing images to the outbox has a queue of its own, `image_storing`, apart
from `image_processing`. The storing jobs waiting are moved to it, where the
Procrastinate tables are in the same database.

Revision ID: a7d3f1c9e5b2
Revises: d4b7a2e8c6f1
Create Date: 2026-12-15 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7d3f1c9e5b2"
down_revision: str | None = "d4b7a2e8c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STORE_TASK = "slidetap:store_batch_images_to_outbox"


def upgrade() -> None:
    op.create_table(
        "queue_pause",
        sa.Column("queue", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("paused_by", sa.String(length=128), nullable=False),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("queue"),
    )
    _move_storing("image_processing", "image_storing")


def downgrade() -> None:
    _move_storing("image_storing", "image_processing")
    op.drop_table("queue_pause")


def _move_storing(from_queue: str, to_queue: str) -> None:
    """Move the storing jobs waiting from one queue to the other."""
    if not sa.inspect(op.get_bind()).has_table("procrastinate_jobs"):
        return
    op.execute(
        sa.text(
            "UPDATE procrastinate_jobs SET queue_name = :to_queue "
            "WHERE task_name = :task AND queue_name = :from_queue "
            "AND status = 'todo'"
        ).bindparams(to_queue=to_queue, from_queue=from_queue, task=STORE_TASK)
    )
