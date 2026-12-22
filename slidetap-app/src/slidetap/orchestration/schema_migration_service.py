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

"""Planning and completing the migration of a project to another root schema,
in the background."""

import logging
from uuid import UUID

from slidetap.model import ProjectMigration
from slidetap.services import MigrationService
from slidetap.task import Scheduler


class SchemaMigrationService:
    """Starts and submits the migration of a project, queueing the task that
    plans or completes it.

    Where the task cannot be queued, the migration is put back as it was, so
    that nothing waits for a task that will not come.
    """

    def __init__(self, migration_service: MigrationService, scheduler: Scheduler):
        self._migration_service = migration_service
        self._scheduler = scheduler
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def start(self, project_uid: UUID) -> ProjectMigration:
        """Create the migration of a project and queue planning it.

        The project is migrating, and nothing can be changed of it, until the
        migration is completed or reverted.

        Raises
        ------
        NotFoundError
            If there is no project with the uid.
        NotAllowedActionError
            If the project cannot be migrated, or not now.
        Exception
            If planning cannot be queued, with the migration reverted.
        """
        migration = self._migration_service.create(project_uid)
        try:
            self._scheduler.plan_migration(project_uid)
        except Exception:
            self._logger.error(
                f"Failed to start migrating project {project_uid}", exc_info=True
            )
            self._migration_service.revert(project_uid)
            raise
        return migration

    def submit(self, project_uid: UUID) -> ProjectMigration:
        """Set a curated migration to be completed and queue completing it.

        Raises
        ------
        NotFoundError
            If there is no project with the uid, or it has no migration.
        NotAllowedActionError
            If the migration is not being curated, or an attribute issue is
            not resolved.
        Exception
            If completing cannot be queued, with the migration back to being
            curated.
        """
        migration = self._migration_service.submit(project_uid)
        try:
            self._scheduler.complete_migration(project_uid)
        except Exception:
            self._logger.error(
                f"Failed to start completing the migration of project {project_uid}",
                exc_info=True,
            )
            self._migration_service.resume_curating(project_uid)
            raise
        return migration
