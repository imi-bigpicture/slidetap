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

import datetime
from uuid import uuid4

import pytest
from decoy import Decoy, matchers

from slidetap.model import (
    Batch,
    BatchStatus,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectNotEditableError,
)
from slidetap.model.batch_status import REMAPPABLE_BATCH_STATUSES
from slidetap.orchestration import RemapService
from slidetap.services import BatchService, ProjectService
from slidetap.task import Scheduler

pytestmark = pytest.mark.unittest


@pytest.fixture()
def project_service(decoy: Decoy):
    return decoy.mock(cls=ProjectService)


@pytest.fixture()
def batch_service(decoy: Decoy):
    return decoy.mock(cls=BatchService)


@pytest.fixture()
def scheduler(decoy: Decoy):
    return decoy.mock(cls=Scheduler)


@pytest.fixture()
def remap_service(
    project_service: ProjectService, batch_service: BatchService, scheduler: Scheduler
):
    return RemapService(project_service, batch_service, scheduler)


def _batch(project: Project, name: str, status: BatchStatus, day: int) -> Batch:
    return Batch(
        uid=uuid4(),
        name=name,
        status=status,
        project_uid=project.uid,
        is_default=False,
        created=datetime.datetime(2021, 1, day),
    )


class TestRemapBatch:
    @pytest.mark.parametrize(
        "status", sorted(REMAPPABLE_BATCH_STATUSES), ids=lambda status: status.name
    )
    def test_a_searched_or_processed_batch_is_queued(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        batch_service: BatchService,
        scheduler: Scheduler,
        batch: Batch,
        status: BatchStatus,
    ):
        # Arrange
        batch.status = status
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)

        # Act
        remapped = remap_service.remap_batch(batch.uid)

        # Assert
        assert remapped == batch
        decoy.verify(scheduler.remap_batch_attributes(batch.uid), times=1)

    @pytest.mark.parametrize(
        "status",
        sorted(set(BatchStatus) - REMAPPABLE_BATCH_STATUSES),
        ids=lambda status: status.name,
    )
    def test_any_other_batch_is_refused(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        batch_service: BatchService,
        scheduler: Scheduler,
        batch: Batch,
        status: BatchStatus,
    ):
        # Arrange
        batch.status = status
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)

        # Act
        with pytest.raises(NotAllowedActionError, match="is not remapped while"):
            remap_service.remap_batch(batch.uid)

        # Assert
        decoy.verify(scheduler.remap_batch_attributes(matchers.Anything()), times=0)

    def test_a_batch_of_a_project_that_cannot_be_changed_is_refused(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        batch_service: BatchService,
        scheduler: Scheduler,
        batch: Batch,
    ):
        """Refused when asked for rather than by the task, which nobody
        would hear."""
        # Arrange
        batch.status = BatchStatus.METADATA_SEARCH_COMPLETE
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.assert_can_change(batch.uid)).then_raise(
            ProjectNotEditableError(uuid4(), "it is view only")
        )

        # Act
        with pytest.raises(ProjectNotEditableError):
            remap_service.remap_batch(batch.uid)

        # Assert
        decoy.verify(scheduler.remap_batch_attributes(matchers.Anything()), times=0)

    def test_a_batch_that_is_not_there_is_not_found(
        self, decoy: Decoy, remap_service: RemapService, batch_service: BatchService
    ):
        # Arrange
        uid = uuid4()
        decoy.when(batch_service.get_optional(uid)).then_return(None)

        # Act & Assert
        with pytest.raises(NotFoundError):
            remap_service.remap_batch(uid)


class TestRemapProject:
    def test_the_batches_that_can_be_remapped_are_queued_and_the_others_skipped(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        project_service: ProjectService,
        batch_service: BatchService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        locked = _batch(project, "locked", BatchStatus.LOCKED, 1)
        processed = _batch(
            project, "processed", BatchStatus.IMAGE_POST_PROCESSING_COMPLETE, 3
        )
        searched = _batch(project, "searched", BatchStatus.METADATA_SEARCH_COMPLETE, 2)
        decoy.when(project_service.get_optional(project.uid)).then_return(project)
        decoy.when(batch_service.get_all(project_uid=project.uid)).then_return(
            [locked, processed, searched]
        )

        # Act
        remap = remap_service.remap_project(project.uid)

        # Assert
        assert remap.queued == [searched, processed]
        assert remap.skipped == [locked]
        decoy.verify(scheduler.remap_batch_attributes(searched.uid), times=1)
        decoy.verify(scheduler.remap_batch_attributes(processed.uid), times=1)
        decoy.verify(scheduler.remap_batch_attributes(locked.uid), times=0)

    def test_a_project_that_cannot_be_changed_has_nothing_queued(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        project_service: ProjectService,
        batch_service: BatchService,
        scheduler: Scheduler,
        project: Project,
    ):
        # Arrange
        first = _batch(project, "first", BatchStatus.METADATA_SEARCH_COMPLETE, 1)
        second = _batch(project, "second", BatchStatus.METADATA_SEARCH_COMPLETE, 2)
        decoy.when(project_service.get_optional(project.uid)).then_return(project)
        decoy.when(batch_service.get_all(project_uid=project.uid)).then_return(
            [first, second]
        )
        decoy.when(batch_service.assert_can_change(second.uid)).then_raise(
            ProjectNotEditableError(uuid4(), "it is exported")
        )

        # Act
        with pytest.raises(ProjectNotEditableError):
            remap_service.remap_project(project.uid)

        # Assert
        decoy.verify(scheduler.remap_batch_attributes(matchers.Anything()), times=0)

    def test_a_project_that_is_not_there_is_not_found(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        project_service: ProjectService,
    ):
        # Arrange
        uid = uuid4()
        decoy.when(project_service.get_optional(uid)).then_return(None)

        # Act & Assert
        with pytest.raises(NotFoundError):
            remap_service.remap_project(uid)
