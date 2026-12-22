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

"""Pausing a queue of the background queue, and choosing the jobs waiting in it
whose priority to change."""

import datetime
from dataclasses import dataclass
from uuid import UUID

from slidetap.model.base_model import CamelCaseBaseModel


class QueuePause(CamelCaseBaseModel):
    """A queue whose workers take no new jobs.

    Jobs a worker had already taken run to the end. The jobs waiting stay in
    the queue as they were, to be taken once the pause ends.
    """

    queue: str
    reason: str | None
    paused_by: str
    paused_at: datetime.datetime
    until: datetime.datetime | None
    """When the pause ends by itself. Nothing for one that lasts until the
    queue is resumed."""


@dataclass(frozen=True)
class JobScope:
    """The project and batch a job is for, where it is for one."""

    project_uid: UUID | None = None
    batch_uid: UUID | None = None


class JobSelector(CamelCaseBaseModel):
    """Which jobs waiting to choose: those matching every part given."""

    queue: str | None = None
    task_name: str | None = None
    project_uid: UUID | None = None
    batch_uid: UUID | None = None

    @property
    def is_empty(self) -> bool:
        """Whether nothing is given, which would choose every job."""
        return (
            self.queue is None
            and self.task_name is None
            and self.project_uid is None
            and self.batch_uid is None
        )

    @property
    def needs_scope(self) -> bool:
        """Whether choosing needs the project or batch of a job."""
        return self.project_uid is not None or self.batch_uid is not None

    def matches_scope(self, scope: JobScope) -> bool:
        """Whether a job of the scope is of the project and batch given."""
        return (self.batch_uid is None or scope.batch_uid == self.batch_uid) and (
            self.project_uid is None or scope.project_uid == self.project_uid
        )


class PriorityChange(CamelCaseBaseModel):
    """What changing the priority of the jobs waiting came to."""

    selector: JobSelector
    waiting: int
    """How many jobs waiting were chosen."""

    changed: int
    """How many of them were given another priority, or would be."""

    unknown_task: int = 0
    """How many were left as they were, being of a task the application does
    not have, so without a priority of its own to reset to."""
