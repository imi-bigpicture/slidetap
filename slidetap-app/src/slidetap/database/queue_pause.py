#    Copyright 2026 SECTRA AB
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""A queue of the background queue whose workers are stopped."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from slidetap.database.db import Base
from slidetap.model import QueuePause


class DatabaseQueuePause(Base):
    """A paused queue, read by the worker process to know which queues to take
    jobs from."""

    __tablename__ = "queue_pause"

    queue: Mapped[str] = mapped_column(String(128), primary_key=True)
    reason: Mapped[str | None] = mapped_column(Text)
    paused_by: Mapped[str] = mapped_column(String(128))
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def model(self) -> QueuePause:
        return QueuePause(
            queue=self.queue,
            reason=self.reason,
            paused_by=self.paused_by,
            paused_at=_in_utc(self.paused_at),
            until=None if self.until is None else _in_utc(self.until),
        )


def _in_utc(value: datetime) -> datetime:
    """The time with its zone, which SQLite does not keep: stored in UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
