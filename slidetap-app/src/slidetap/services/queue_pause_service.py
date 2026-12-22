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

"""The queues of the background queue whose workers take no new jobs."""

from datetime import UTC, datetime

from sqlalchemy import ColumnElement, delete, func, or_, select

from slidetap.database import DatabaseQueuePause
from slidetap.model import QueuePause
from slidetap.services.database_service import DatabaseService


class QueuePauseService:
    """Pauses and resumes queues, for the worker process to read.

    A pause with an end is over once the end has passed, by the database's
    clock, whether or not the queue is resumed.
    """

    def __init__(self, database_service: DatabaseService):
        self._database_service = database_service

    def pause(
        self,
        queue: str,
        reason: str | None,
        paused_by: str,
        until: datetime | None,
    ) -> QueuePause:
        """Pause the queue, until the time given or until it is resumed.

        A queue already paused has its pause replaced.
        """
        with self._database_service.get_session() as session:
            session.execute(
                delete(DatabaseQueuePause).where(DatabaseQueuePause.queue == queue)
            )
            database_pause = DatabaseQueuePause(
                queue=queue,
                reason=reason,
                paused_by=paused_by,
                paused_at=datetime.now(UTC),
                until=None if until is None else until.astimezone(UTC),
            )
            session.add(database_pause)
            session.flush()
            return database_pause.model

    def resume(self, queue: str) -> QueuePause | None:
        """End the pause of the queue, giving the pause, or nothing if the
        queue was not paused."""
        with self._database_service.get_session() as session:
            database_pause = session.scalar(
                select(DatabaseQueuePause).where(
                    DatabaseQueuePause.queue == queue, self._in_force()
                )
            )
            pause = None if database_pause is None else database_pause.model
            session.execute(
                delete(DatabaseQueuePause).where(DatabaseQueuePause.queue == queue)
            )
            return pause

    def get_pauses(self) -> list[QueuePause]:
        """The pauses in force, oldest first. Those that are over are removed."""
        with self._database_service.get_session() as session:
            session.execute(delete(DatabaseQueuePause).where(~self._in_force()))
            return [
                database_pause.model
                for database_pause in session.scalars(
                    select(DatabaseQueuePause).order_by(DatabaseQueuePause.paused_at)
                )
            ]

    def paused_queues(self) -> set[str]:
        """The names of the queues paused now."""
        with self._database_service.get_session() as session:
            return set(
                session.scalars(
                    select(DatabaseQueuePause.queue).where(self._in_force())
                )
            )

    @staticmethod
    def _in_force() -> ColumnElement[bool]:
        return or_(
            DatabaseQueuePause.until.is_(None),
            DatabaseQueuePause.until > func.now(),
        )
