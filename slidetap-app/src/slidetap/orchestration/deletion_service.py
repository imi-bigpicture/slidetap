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

"""Deleting a project or a batch, in the background."""

import logging
from uuid import UUID

from slidetap.model import Batch, NotFoundError, Project
from slidetap.services import BatchService, ProjectService
from slidetap.task import Scheduler


class DeletionService:
    """Marks a project or a batch as deleting and queues the task that deletes
    it.

    What is marked as deleting is listed as such until the task has removed it.
    If the task cannot be queued, it stays marked as deleting, and deleting it
    again queues the task again.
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

    def delete_project(self, project_uid: UUID) -> Project:
        """Mark a project as deleting and queue its deletion.

        Raises
        ------
        NotFoundError
            If there is no project with the uid.
        NotAllowedActionError
            If the project is being exported or a worker holds one of its
            batches.
        """
        if self._project_service.get_optional(project_uid) is None:
            raise NotFoundError(f"Project {project_uid} not found.")
        deleting = self._project_service.set_as_deleting(project_uid)
        self._logger.info(f"Scheduling deletion of project {project_uid}.")
        self._scheduler.delete_project(deleting)
        return deleting

    def delete_batch(self, batch_uid: UUID) -> Batch:
        """Mark a batch as deleting and queue its deletion.

        Raises
        ------
        NotFoundError
            If there is no batch with the uid.
        NotAllowedActionError
            For the default batch, a batch a worker holds, and a curated batch.
        """
        if self._batch_service.get_optional(batch_uid) is None:
            raise NotFoundError(f"Batch {batch_uid} not found.")
        deleting = self._batch_service.set_as_deleting(batch_uid)
        self._logger.info(f"Scheduling deletion of batch {batch_uid}.")
        self._scheduler.delete_batch(deleting)
        return deleting
