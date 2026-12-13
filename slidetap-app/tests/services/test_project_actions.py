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

"""Completing, exporting and deleting a project, and deleting a batch, as the
web app and the ``slidetap`` command both ask for them."""

from contextlib import nullcontext
from uuid import UUID, uuid4

import pytest
from decoy import Decoy
from decoy.matchers import Anything
from sqlalchemy.orm import Session

from slidetap.application_policy import ApplicationPolicy
from slidetap.database import DatabaseProject
from slidetap.external_interfaces import MetadataExportInterface
from slidetap.model import (
    Batch,
    BatchStatus,
    MissingPseudonymsError,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectNotCompletedError,
    ProjectStatus,
)
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
)
from slidetap.services import (
    BatchService,
    DatabaseService,
    ItemService,
    ProjectService,
    SchemaService,
)
from slidetap.task import Scheduler

pytestmark = pytest.mark.unittest


@pytest.fixture()
def scheduler(decoy: Decoy) -> Scheduler:
    return decoy.mock(cls=Scheduler)


@pytest.fixture()
def project_service(decoy: Decoy) -> ProjectService:
    return decoy.mock(cls=ProjectService)


@pytest.fixture()
def batch_service(decoy: Decoy) -> BatchService:
    return decoy.mock(cls=BatchService)


@pytest.fixture()
def item_service(decoy: Decoy) -> ItemService:
    return decoy.mock(cls=ItemService)


class TestCompleteProject:
    @pytest.fixture()
    def session(self, decoy: Decoy) -> Session:
        return decoy.mock(cls=Session)

    @pytest.fixture()
    def database_service(self, decoy: Decoy, session: Session) -> DatabaseService:
        database_service = decoy.mock(cls=DatabaseService)
        decoy.when(database_service.get_session()).then_return(nullcontext(session))
        return database_service

    @pytest.fixture()
    def stored(self) -> list[UUID]:
        """The projects the service went on to store."""
        return []

    @pytest.fixture()
    def image_pipeline_service(
        self,
        decoy: Decoy,
        scheduler: Scheduler,
        batch_service: BatchService,
        database_service: DatabaseService,
        stored: list[UUID],
        monkeypatch: pytest.MonkeyPatch,
    ) -> ImagePipelineService:
        service = ImagePipelineService(
            scheduler=scheduler,
            batch_service=batch_service,
            schema_service=decoy.mock(cls=SchemaService),
            database_service=database_service,
            application_policy=ApplicationPolicy(),
        )
        monkeypatch.setattr(service, "store_project", stored.append)
        return service

    def stored_project(
        self,
        decoy: Decoy,
        database_service: DatabaseService,
        session: Session,
        project: Project,
        completed: bool,
    ) -> None:
        database_project = decoy.mock(cls=DatabaseProject)
        decoy.when(database_project.completed).then_return(completed)
        decoy.when(database_project.model).then_return(project)
        decoy.when(
            database_service.get_optional_project(session, project.uid)
        ).then_return(database_project)

    def test_a_completed_project_is_stored(
        self,
        decoy: Decoy,
        image_pipeline_service: ImagePipelineService,
        database_service: DatabaseService,
        session: Session,
        project: Project,
        stored: list[UUID],
    ):
        # Arrange
        self.stored_project(decoy, database_service, session, project, True)

        # Act
        completed = image_pipeline_service.complete_project(project.uid)

        # Assert
        assert completed == project
        assert stored == [project.uid]

    def test_a_project_not_completed_is_refused_and_not_stored(
        self,
        decoy: Decoy,
        image_pipeline_service: ImagePipelineService,
        database_service: DatabaseService,
        session: Session,
        project: Project,
        stored: list[UUID],
    ):
        # Arrange
        self.stored_project(decoy, database_service, session, project, False)

        # Act & Assert
        with pytest.raises(ProjectNotCompletedError, match="all curated"):
            image_pipeline_service.complete_project(project.uid)
        assert stored == []

    def test_an_unknown_project_is_not_found(
        self,
        image_pipeline_service: ImagePipelineService,
        stored: list[UUID],
    ):
        # Act & Assert
        with pytest.raises(NotFoundError):
            image_pipeline_service.complete_project(uuid4())
        assert stored == []


class TestExportProject:
    @pytest.fixture()
    def metadata_export_service(
        self,
        decoy: Decoy,
        scheduler: Scheduler,
        project_service: ProjectService,
        batch_service: BatchService,
        item_service: ItemService,
    ) -> MetadataExportService:
        return MetadataExportService(
            scheduler=scheduler,
            project_service=project_service,
            batch_service=batch_service,
            item_service=item_service,
            database_service=decoy.mock(cls=DatabaseService),
            schema_service=decoy.mock(cls=SchemaService),
            metadata_export_interface=decoy.mock(cls=MetadataExportInterface),
            application_policy=ApplicationPolicy(),
        )

    def test_an_exportable_project_is_exported(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        project_service: ProjectService,
        item_service: ItemService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        decoy.when(project_service.get_exportable(project.uid)).then_return(project)
        decoy.when(
            item_service.items_missing_pseudonym(project.dataset_uid)
        ).then_return(0)

        # Act
        exported = metadata_export_service.export_project(project.uid)

        # Assert
        assert exported == project
        decoy.verify(project_service.set_as_exporting(project), times=1)
        decoy.verify(scheduler.metadata_project_export(project), times=1)

    def test_a_project_with_items_missing_a_pseudonym_is_refused(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        project_service: ProjectService,
        item_service: ItemService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        decoy.when(project_service.get_exportable(project.uid)).then_return(project)
        decoy.when(
            item_service.items_missing_pseudonym(project.dataset_uid)
        ).then_return(2)

        # Act & Assert
        with pytest.raises(MissingPseudonymsError, match="2 items to export"):
            metadata_export_service.export_project(project.uid)
        decoy.verify(project_service.set_as_exporting(Anything()), times=0)
        decoy.verify(scheduler.metadata_project_export(Anything()), times=0)

    def test_a_project_not_wholly_stored_is_refused(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        project_service: ProjectService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        decoy.when(project_service.get_exportable(project.uid)).then_raise(
            NotAllowedActionError("2 selected images are not stored")
        )

        # Act & Assert
        with pytest.raises(NotAllowedActionError, match="not stored"):
            metadata_export_service.export_project(project.uid)
        decoy.verify(scheduler.metadata_project_export(Anything()), times=0)


class TestDeletionService:
    @pytest.fixture()
    def deletion_service(
        self,
        project_service: ProjectService,
        batch_service: BatchService,
        scheduler: Scheduler,
    ) -> DeletionService:
        return DeletionService(project_service, batch_service, scheduler)

    def test_a_project_is_marked_and_its_deletion_queued(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        project_service: ProjectService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        deleting = project.model_copy(update={"status": ProjectStatus.DELETING})
        decoy.when(project_service.get_optional(project.uid)).then_return(project)
        decoy.when(project_service.set_as_deleting(project.uid)).then_return(deleting)

        # Act
        result = deletion_service.delete_project(project.uid)

        # Assert
        assert result == deleting
        decoy.verify(scheduler.delete_project(deleting), times=1)

    def test_a_refused_project_deletion_queues_nothing(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        project_service: ProjectService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        decoy.when(project_service.get_optional(project.uid)).then_return(project)
        decoy.when(project_service.set_as_deleting(project.uid)).then_raise(
            NotAllowedActionError("Cannot delete project while it is exporting")
        )

        # Act & Assert
        with pytest.raises(NotAllowedActionError, match="exporting"):
            deletion_service.delete_project(project.uid)
        decoy.verify(scheduler.delete_project(Anything()), times=0)

    def test_an_unknown_project_is_not_found(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        project_service: ProjectService,
        scheduler: Scheduler,
    ):
        # Arrange
        uid = uuid4()
        decoy.when(project_service.get_optional(uid)).then_return(None)

        # Act & Assert
        with pytest.raises(NotFoundError):
            deletion_service.delete_project(uid)
        decoy.verify(project_service.set_as_deleting(Anything()), times=0)

    def test_a_batch_is_marked_and_its_deletion_queued(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        batch_service: BatchService,
        scheduler: Scheduler,
        batch: Batch,
    ):
        # Arrange
        deleting = batch.model_copy(update={"status": BatchStatus.DELETING})
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_return(deleting)

        # Act
        result = deletion_service.delete_batch(batch.uid)

        # Assert
        assert result == deleting
        decoy.verify(scheduler.delete_batch(deleting), times=1)

    def test_a_batch_whose_deletion_cannot_be_queued_stays_deleting(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        batch_service: BatchService,
        scheduler: Scheduler,
        batch: Batch,
    ):
        """Deleting it again queues the deletion again."""
        # Arrange
        deleting = batch.model_copy(update={"status": BatchStatus.DELETING})
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_return(deleting)
        decoy.when(scheduler.delete_batch(deleting)).then_raise(
            RuntimeError("queue unavailable")
        )

        # Act & Assert
        with pytest.raises(RuntimeError, match="queue unavailable"):
            deletion_service.delete_batch(batch.uid)
        decoy.verify(batch_service.set_as_deleting(batch.uid), times=1)

    def test_an_unknown_batch_is_not_found(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        batch_service: BatchService,
    ):
        # Arrange
        uid = uuid4()
        decoy.when(batch_service.get_optional(uid)).then_return(None)

        # Act & Assert
        with pytest.raises(NotFoundError):
            deletion_service.delete_batch(uid)
        decoy.verify(batch_service.set_as_deleting(Anything()), times=0)
