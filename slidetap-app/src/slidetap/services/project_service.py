#    Copyright 2024 SECTRA AB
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

"""Service for accessing projects and project items."""

import datetime
import logging
from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from slidetap.database import DatabaseProject
from slidetap.model import (
    BatchStatus,
    ImageStatus,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectActions,
    ProjectStatus,
    SeedClearedError,
)
from slidetap.model.batch_status import RUNNING_BATCH_STATUSES
from slidetap.services import AttributeService
from slidetap.services.batch_service import BatchService
from slidetap.services.database_service import DatabaseService
from slidetap.services.mapper_service import MapperService
from slidetap.services.migration.migration_service import MigrationService
from slidetap.services.schema_service import SchemaService
from slidetap.services.storage_service import StorageService
from slidetap.services.validation_service import ValidationService


class ProjectService:
    def __init__(
        self,
        attribute_service: AttributeService,
        batch_service: BatchService,
        schema_service: SchemaService,
        validation_service: ValidationService,
        mapper_service: MapperService,
        database_service: DatabaseService,
        storage_service: StorageService,
        migration_service: MigrationService,
    ):
        self._attribute_service = attribute_service
        self._batch_service = batch_service
        self._schema_service = schema_service
        self._validation_service = validation_service
        self._mapper_service = mapper_service
        self._database_service = database_service
        self._storage_service = storage_service
        self._migration_service = migration_service
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def create(
        self,
        project: Project,
        session: Session | None = None,
    ) -> Project:
        """Create a project on its dataset, validating both."""
        with self._database_service.get_session(session) as session:
            existing = self._database_service.get_optional_project(session, project)
            if existing:
                return existing.model
            mappers = [
                mapper
                for group in project.mapper_groups
                for mapper in self._database_service.get_mapper_group(
                    session, group
                ).mappers
            ]
            attributes = self._mapper_service.apply_mappers_to_attributes(
                project.attributes.values(),
                mappers,
                validate=False,
                session=session,
            )
            database_attributes = self._attribute_service.create_or_update_attributes(
                attributes, session=session
            )
            database_project = self._database_service.add_project(session, project)
            database_project.attributes = set(database_attributes)
            database_project.dataset = self._database_service.get_dataset(
                session, project.dataset_uid
            )

            self._validation_service.validate_project_attributes(
                database_project, session=session
            )
            self._validation_service.validate_dataset_attributes(
                database_project.dataset, session=session
            )
            session.flush()

            mappers = [
                mapper
                for group in database_project.mapper_groups
                for mapper in group.mappers
            ]
            self._logger.info(
                f"Project {database_project.uid} created with mapping groups "
                f"{database_project.mapper_groups} and mappers {mappers}."
            )
            return database_project.model

    def get(self, uid: UUID) -> Project:
        with self._database_service.get_session() as session:
            project = self._database_service.get_project(session, uid)
            return project.model

    def get_optional(self, uid: UUID) -> Project | None:
        with self._database_service.get_session() as session:
            project = self._database_service.get_optional_project(session, uid)
            if project is None:
                return None
            return project.model

    def get_completed(self, uid: UUID) -> Project | None:
        """The project, None where it is not completed.

        What is only done with a completed project, such as storing its images
        or giving it new pseudonyms, is refused for one that is not.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_project(session, uid)
            if not project.completed:
                return None
            return project.model

    def get_exportable(self, uid: UUID) -> Project:
        """Get the project, where it can be exported.

        Raises
        ------
        NotAllowedActionError
            If the project is not wholly in the outbox, as `assert_can_export`
            refuses it.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_project(session, uid)
            self.assert_can_export(project, session)
            return project.model

    def get_settled(self, uid: UUID) -> Project:
        """Get the project, where it is completed, exported or failed.

        Raises
        ------
        NotAllowedActionError
            If the project is not settled, as `assert_settled` refuses it.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_project(session, uid)
            self.assert_settled(project)
            return project.model

    def get_seed(self, uid: UUID) -> UUID | None:
        """The project's importer seed, for whatever an importer derives from it.

        Never on the ``Project`` model: its only job is to be hashed, so
        nothing outside a service that needs it for that reads it back.
        """
        with self._database_service.get_session() as session:
            return self._database_service.get_project(session, uid).seed

    def get_export_seed(self, dataset_uid: UUID) -> UUID:
        """The seed of the project of the dataset, for an export that derives
        what it writes from it, see `get_seed`.

        So that once the seed is cleared, see `clear_seed`, nothing exported
        can be derived again, and the project is not exported again.

        Raises
        ------
        SeedClearedError
            If the seed of the project has been cleared.
        """
        with self._database_service.get_session() as session:
            project = session.scalars(
                select(DatabaseProject).where(
                    DatabaseProject.dataset_uid == dataset_uid
                )
            ).one()
            if project.seed is None:
                raise SeedClearedError(project.uid)
            return project.seed

    def clear_seed(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        """Take the importer seed off the project.

        Severs whatever an importer derives from it from ever being derived
        the way it was before, without touching anything already derived:
        nothing recomputes those on its own. There is no way back -- nothing
        remints a cleared seed.
        """
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            self._schema_service.assert_can_change(project, session)
            project.seed = None
            self._logger.info(f"Cleared the importer seed of project {project.uid}.")
            session.commit()
            return project.model

    def get_all(self, root_schema_uid: UUID | None = None) -> Iterable[Project]:
        """Every project, or those on one root."""
        with self._database_service.get_session() as session:
            projects = self._database_service.get_all_projects(
                session, root_schema_uid, load_relations=True
            )
            return [project.model for project in projects]

    def get_actions(self, uid: UUID) -> ProjectActions:
        """Tell what a project is offered.

        Parameters
        ----------
        uid: UUID
            The uid of the project.

        Returns
        -------
        ProjectActions
            Whether the project can be changed, whether its root has a
            migration, and, where it has, why the project cannot be migrated.

        Raises
        ------
        NotFoundError
            If there is no project of the uid.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_optional_project(session, uid)
            if project is None:
                raise NotFoundError(f"Project {uid} not found")
            migration_available = (
                self._schema_service.migration_of(project.root_schema_uid) is not None
            )
            return ProjectActions(
                edit=self._schema_service.can_change(project, session),
                migration_available=migration_available,
                migrate_refusal=(
                    self._migration_service.migrate_refusal(project, session)
                    if migration_available
                    else None
                ),
            )

    def update(self, project: Project) -> Project | None:
        with self._database_service.get_session() as session:
            database_project = self._database_service.get_optional_project(
                session, project.uid
            )
            if database_project is None:
                return None
            self._schema_service.assert_can_change(database_project, session)
            database_project.name = project.name
            mapper_groups = [
                self._database_service.get_mapper_group(session, group)
                for group in project.mapper_groups
            ]
            mappers = [mapper for group in mapper_groups for mapper in group.mappers]
            attributes = self._mapper_service.apply_mappers_to_attributes(
                project.attributes.values(),
                mappers,
                validate=False,
                session=session,
            )
            database_project.attributes = set(
                self._attribute_service.create_or_update_attributes(
                    attributes, session=session, held=database_project.attributes
                )
            )
            database_project.mapper_groups = set(mapper_groups)

            self._validation_service.validate_project_attributes(
                database_project, session=session
            )
            session.commit()
            return database_project.model

    def delete(self, uid: UUID) -> bool | None:
        """Remove the project, its batches and everything they hold.

        Only a project marked as deleting, which is what is set before the task
        that calls this is deferred. The items of every batch go in one bulk
        delete, so that nothing in one batch is left pointing at what went
        with another, and the project and its dataset with what the ORM
        cascades from them. One transaction, and the project's folders go once
        it is committed.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_optional_project(session, uid)
            if project is None:
                return None
            if not project.deleting:
                raise NotAllowedActionError(
                    f"Can only delete a {ProjectStatus.DELETING.name} project, "
                    f"was {project.status.name}"
                )
            model = project.model
            batch_uids = [batch.uid for batch in project.batches]
            self._database_service.delete_items_of_batches(session, batch_uids)
            for batch_uid in batch_uids:
                self._database_service.delete_batch(session, batch_uid)
            # The batches were read before their rows went.
            session.expire(project)
            session.delete(project)
            session.commit()
        self._storage_service.cleanup_project(model)
        self._logger.info(f"Deleted project {uid}.")
        return True

    def set_as_deleting(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        """Mark the project for deletion, ahead of the task that deletes it.

        Not while it is being exported, and not while a worker holds one of
        its batches: what a task writes to a project being deleted is written
        to nothing.
        """
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            # Not while a migration may be writing to it.
            self._assert_can_delete(project)
            if project.exporting:
                raise NotAllowedActionError(
                    f"Cannot delete project {project.uid} while it is "
                    f"{project.status.name}; wait for the export to finish."
                )
            running = next(
                (
                    batch
                    for batch in project.batches
                    if batch.status in RUNNING_BATCH_STATUSES
                ),
                None,
            )
            if running is not None:
                raise NotAllowedActionError(
                    f"Cannot delete project {project.uid} while batch "
                    f"{running.uid} is {running.status.name}; wait for the "
                    "current operation to finish."
                )
            project.status = ProjectStatus.DELETING
            self._logger.info(f"Project {project.uid} set as deleting.")
            session.commit()
            return project.model

    def set_as_failed(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
        message: str | None = None,
    ) -> Project:
        """Set the project as failed. The message goes to the log: a project
        has no status message of its own."""
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            project.status = ProjectStatus.FAILED
            self._logger.info(f"Project {project.uid} set as failed: {message}")
            session.commit()
            return project.model

    def assert_settled(self, project: DatabaseProject) -> None:
        """Refuse a pseudonym or private attribute operation on an unsettled project.

        The operations are for a completed, exported or failed project. One still
        being curated would take in new items that are not unlinked, and one being
        exported or deleted is read or written by something else meanwhile.
        """
        if not (project.completed or project.export_complete or project.failed):
            raise NotAllowedActionError(
                "Only a completed, exported or failed project can be changed this "
                f"way, was {project.status.name}."
            )

    def assert_can_export(self, project: DatabaseProject, session: Session) -> None:
        """Refuse to export a project that is not wholly in the outbox.

        The bundle names every selected item, and an image is named with the
        file that was stored for it. A batch being deleted, or an image that
        never reached the outbox, would be named with nothing behind it, and
        that is how a batch delete that was interrupted once put tens of
        thousands of never-processed images into an export.
        """
        if not project.completed:
            raise NotAllowedActionError(
                f"Can only export a {ProjectStatus.COMPLETED.name} project, "
                f"was {project.status.name}."
            )
        alone = next((batch for batch in project.batches if batch.stored_alone), None)
        if alone is not None:
            # The project bundle would name items whose images are elsewhere.
            # Checked first, as fixing anything else would not help.
            raise NotAllowedActionError(
                f"Cannot export project {project.uid}: batch {alone.name} "
                "is stored on its own. Export each batch on its own."
            )
        for batch in project.batches:
            if batch.status in (BatchStatus.DELETING, BatchStatus.DELETED):
                raise NotAllowedActionError(
                    f"Cannot export project {project.uid}: batch {batch.uid} "
                    "is being deleted."
                )
            if not batch.completed:
                raise NotAllowedActionError(
                    f"Cannot export project {project.uid}: batch {batch.uid} "
                    f"is {batch.status.name}, not {BatchStatus.COMPLETED.name}."
                )
        if not project.valid:
            raise NotAllowedActionError(
                f"Cannot export project {project.uid}: its attributes are not valid."
            )
        for image_schema in self._schema_service.root_of(
            project, session
        ).images.values():
            selected = self._database_service.get_item_count(
                session, image_schema, dataset=project.dataset_uid, selected=True
            )
            stored = self._database_service.get_item_count(
                session,
                image_schema,
                dataset=project.dataset_uid,
                selected=True,
                status_filter=[ImageStatus.STORED],
            )
            if selected != stored:
                raise NotAllowedActionError(
                    f"Cannot export project {project.uid}: {selected - stored} "
                    f"selected {image_schema.name} image(s) are not stored."
                )

    @staticmethod
    def _assert_can_delete(project: DatabaseProject) -> None:
        """Refuse deleting a project a migration may be writing to.

        Parameters
        ----------
        project: DatabaseProject
            The project.

        Raises
        ------
        NotAllowedActionError
            If the project is being migrated.
        """
        if project.status == ProjectStatus.MIGRATING:
            raise NotAllowedActionError(
                "The project cannot be deleted: the project is being migrated."
            )

    def set_as_in_progress(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            if project.status != ProjectStatus.IN_PROGRESS:
                project.status = ProjectStatus.IN_PROGRESS
                session.commit()
            self._logger.info(f"Project {project.uid} set as in progress.")
            return project.model

    def set_as_export_complete(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            if project.status != ProjectStatus.EXPORTING:
                error = (
                    f"Can only set {ProjectStatus.EXPORTING} project as "
                    f"{ProjectStatus.EXPORT_COMPLETE}, was {project.status}"
                )
                raise Exception(error)
            project.status = ProjectStatus.EXPORT_COMPLETE
            # Kept whatever the status is set to after: what was exported is out
            # there as it was.
            project.exported = datetime.datetime.now()
            project.status_message = None
            self._logger.info(f"Project {project.uid} set as export complete.")
            session.commit()
            return project.model

    def set_as_exporting(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            if not project.completed:
                error = (
                    f"Can only set {ProjectStatus.COMPLETED} project as "
                    f"{ProjectStatus.EXPORTING}, was {project.status}"
                )
                raise NotAllowedActionError(error)
            project.status = ProjectStatus.EXPORTING
            project.status_message = None
            self._logger.info(f"Project {project.uid} set as exporting.")
            session.commit()
            return project.model

    def revert_export(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
        message: str | None = None,
    ) -> Project:
        """Set a project whose export failed back to completed, with a message
        for the user."""
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            if project.status != ProjectStatus.EXPORTING:
                error = (
                    f"Can only revert {ProjectStatus.EXPORTING} project to "
                    f"{ProjectStatus.COMPLETED}, was {project.status}"
                )
                raise Exception(error)
            project.status = ProjectStatus.COMPLETED
            project.status_message = message[:512] if message is not None else None
            self._logger.info(f"Project {project.uid} export reverted to completed.")
            session.commit()
            return project.model

    def set_as_complete(
        self,
        project: UUID | Project | DatabaseProject,
        session: Session | None = None,
    ) -> Project:
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project)
            if not project.in_progress:
                error = (
                    f"Can only set {ProjectStatus.IN_PROGRESS} project as "
                    f"{ProjectStatus.COMPLETED}, was {project.status}"
                )
                raise Exception(error)
            project.status = ProjectStatus.COMPLETED
            self._logger.info(f"Project {project.uid} set as complete.")
            session.commit()
            return project.model

    # def lock(
    #     self,
    #     project: Union[UUID, Project, DatabaseProject],
    #     session: Optional[Session] = None,
    # ) -> Project:
    #     with self._database_service.get_session(session) as session:
    #         project = self._database_service.get_project(session, project)
    #         project.locked = True
    #         items = self._database_service.get_items(session, project.uid)
    #         for item in items:
    #             item.locked = True
    #             for attribute in item.attributes:
    #                 attribute.locked = True
    #         session.commit()
    #         return project.model
