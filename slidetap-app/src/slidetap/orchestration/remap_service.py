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

"""Applying the mappers of a project to its batches again, in the background."""

import logging
from dataclasses import dataclass, field
from uuid import UUID

from slidetap.model import Batch, NotAllowedActionError, NotFoundError
from slidetap.model.batch_status import REMAPPABLE_BATCH_STATUSES
from slidetap.services import BatchService, ProjectService
from slidetap.task import Scheduler


@dataclass
class ProjectRemap:
    """The batches of a project a remap was queued for, and those left as they
    are."""

    queued: list[Batch] = field(default_factory=list)
    skipped: list[Batch] = field(default_factory=list)
    """Batches not searched, pre-processed or processed, which are not
    remapped: a worker may be writing to them, or what they hold is stored."""


class RemapService:
    """Queues the task that applies the mappers of a project to a batch again.

    Only a batch that is searched, pre-processed or processed is remapped, in a
    project that can be changed: one a worker is writing to would be written
    over, and what a curated or stored batch holds is what was handed over.
    """

    def __init__(
        self,
        project_service: ProjectService,
        batch_service: BatchService,
        scheduler: Scheduler,
    ):
        self._project_service = project_service
        self._batch_service = batch_service
        self._scheduler = scheduler
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    @staticmethod
    def remap_refusal(batch: Batch) -> str | None:
        """Why the status of a batch keeps it from being remapped, or None if
        it does not."""
        if batch.status in REMAPPABLE_BATCH_STATUSES:
            return None
        status = batch.status.name.lower().replace("_", " ")
        return (
            f"Batch {batch.name} is not remapped while {status}: only a batch "
            "that is searched, pre-processed or processed is."
        )

    def remap_batch(self, batch_uid: UUID) -> Batch:
        """Queue applying the mappers of the project to a batch again.

        Raises
        ------
        NotFoundError
            If there is no batch with the uid.
        NotAllowedActionError
            If the batch is not searched, pre-processed or processed, or the
            project cannot be changed.
        """
        batch = self._batch_service.get_optional(batch_uid)
        if batch is None:
            raise NotFoundError(f"Batch {batch_uid} not found.")
        refusal = self.remap_refusal(batch)
        if refusal is not None:
            raise NotAllowedActionError(refusal)
        # Refused here rather than by the task, which nobody would hear.
        self._batch_service.assert_can_change(batch_uid)
        self._logger.info(f"Scheduling remap of batch {batch_uid}.")
        self._scheduler.remap_batch_attributes(batch_uid)
        return batch

    def remap_project(self, project_uid: UUID) -> ProjectRemap:
        """Queue applying the mappers of a project again to each of its batches
        that can be remapped, leaving the others as they are.

        Raises
        ------
        NotFoundError
            If there is no project with the uid.
        NotAllowedActionError
            If the project cannot be changed.
        """
        if self._project_service.get_optional(project_uid) is None:
            raise NotFoundError(f"Project {project_uid} not found.")
        remap = ProjectRemap()
        for batch in sorted(
            self._batch_service.get_all(project_uid=project_uid),
            key=lambda batch: batch.created,
        ):
            if self.remap_refusal(batch) is None:
                remap.queued.append(batch)
            else:
                remap.skipped.append(batch)
        # Every batch is checked before any is queued, so that a project that
        # cannot be changed has nothing queued.
        for batch in remap.queued:
            self._batch_service.assert_can_change(batch.uid)
        for batch in remap.queued:
            self._logger.info(f"Scheduling remap of batch {batch.uid}.")
            self._scheduler.remap_batch_attributes(batch.uid)
        return remap

    def remapping_is_queued(self, batch_uid: UUID) -> bool:
        """Whether a remap of the batch is waiting in the queue or running."""
        return self._scheduler.remapping_is_queued(batch_uid)

    def remapping_failed(self, batch_uid: UUID) -> bool:
        """Whether the latest remap of the batch failed, with no retry left."""
        return self._scheduler.remapping_failed(batch_uid)
