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

import io
from http import HTTPStatus
from uuid import uuid4

import pytest
from decoy import Decoy
from decoy.matchers import Anything
from dishka import Provider, Scope, make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI
from fastapi.testclient import TestClient

from slidetap.external_interfaces import FileParseError
from slidetap.model import (
    Batch,
    BatchStatus,
    BatchStoringProgress,
    NotAllowedActionError,
    ProjectNotEditableError,
)
from slidetap.orchestration import (
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
)
from slidetap.services import BatchService
from slidetap.task import Scheduler
from slidetap.web.app_factory import SlideTapWebAppFactory
from slidetap.web.routers import batch_router
from slidetap.web.services import LoginService


@pytest.fixture()
def login_service(decoy: Decoy):
    return decoy.mock(cls=LoginService)


@pytest.fixture()
def batch_service(decoy: Decoy):
    return decoy.mock(cls=BatchService)


@pytest.fixture()
def image_pipeline_service(decoy: Decoy):
    return decoy.mock(cls=ImagePipelineService)


@pytest.fixture()
def metadata_import_service(decoy: Decoy):
    return decoy.mock(cls=MetadataImportService)


@pytest.fixture()
def metadata_export_service(decoy: Decoy):
    return decoy.mock(cls=MetadataExportService)


@pytest.fixture()
def scheduler(decoy: Decoy):
    return decoy.mock(cls=Scheduler)


@pytest.fixture()
def batch_router_app(
    simple_app: FastAPI,
    login_service: LoginService,
    batch_service: BatchService,
    image_pipeline_service: ImagePipelineService,
    metadata_import_service: MetadataImportService,
    metadata_export_service: MetadataExportService,
    scheduler: Scheduler,
):
    service_provider = Provider(scope=Scope.APP)
    service_provider.provide(lambda: scheduler, provides=Scheduler)
    service_provider.provide(lambda: login_service, provides=LoginService)
    service_provider.provide(lambda: batch_service, provides=BatchService)
    service_provider.provide(lambda: scheduler, provides=Scheduler)
    service_provider.provide(
        lambda: image_pipeline_service, provides=ImagePipelineService
    )
    service_provider.provide(
        lambda: metadata_import_service, provides=MetadataImportService
    )
    service_provider.provide(
        lambda: metadata_export_service, provides=MetadataExportService
    )

    container = make_async_container(service_provider)
    simple_app.include_router(batch_router, tags=["batch"])
    setup_dishka(container, simple_app)
    yield simple_app


@pytest.fixture()
def test_client(batch_router_app: FastAPI):
    with TestClient(batch_router_app) as client:
        yield client


@pytest.mark.unittest
class TestSlideTapBatchRouter:
    @pytest.mark.parametrize(
        ("path", "method"), [("complete", "set_as_locked"), ("reopen", "reopen")]
    )
    def test_a_batch_of_a_project_that_cannot_be_changed_is_refused_with_409(
        self,
        decoy: Decoy,
        batch_router_app: FastAPI,
        batch: Batch,
        batch_service: BatchService,
        path: str,
        method: str,
    ):
        """As on every endpoint, rather than as a bad request."""
        # Arrange
        batch_router_app.add_exception_handler(
            ProjectNotEditableError, SlideTapWebAppFactory._refuse_change
        )
        decoy.when(getattr(batch_service, method)(batch.uid)).then_raise(
            ProjectNotEditableError(uuid4(), "view only")
        )

        # Act
        with TestClient(batch_router_app) as client:
            response = client.post(f"api/batches/batch/{batch.uid}/{path}")

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT

    def test_update_batch_with_a_body_for_another_batch_is_refused(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
    ):
        # Arrange
        path_uid = uuid4()

        # Act
        response = test_client.post(
            f"api/batches/batch/{path_uid}",
            json=batch.model_dump(mode="json", by_alias=True),
        )

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST
        decoy.verify(batch_service.update(Anything()), times=0)

    def test_update_batch_with_a_body_for_the_batch_is_saved(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
    ):
        # Arrange
        decoy.when(batch_service.update(Anything())).then_return(batch)

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}",
            json=batch.model_dump(mode="json", by_alias=True),
        )

        # Assert
        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize("queued", [True, False])
    def test_storing_progress_is_got(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch_service: BatchService,
        scheduler: Scheduler,
        queued: bool,
    ):
        # Arrange
        uid = uuid4()
        decoy.when(batch_service.get_storing_progress(uid)).then_return(
            BatchStoringProgress(batch_uid=uid, total=10, stored=4, failed=1)
        )
        decoy.when(scheduler.storing_is_queued(uid)).then_return(queued)

        # Act
        response = test_client.get(f"api/batches/batch/{uid}/storing")

        # Assert
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "batchUid": str(uid),
            "total": 10,
            "stored": 4,
            "failed": 1,
            "running": queued,
        }

    def test_delete_batch_not_found(
        self, decoy: Decoy, test_client: TestClient, batch_service: BatchService
    ):
        # Arrange
        uid = uuid4()
        decoy.when(batch_service.get_optional(uid)).then_return(None)

        # Act
        response = test_client.delete(f"api/batches/batch/{uid}")

        # Assert
        assert response.status_code == HTTPStatus.NOT_FOUND

    def test_delete_default_batch_is_refused(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
    ):
        # Arrange
        assert batch.is_default
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_raise(
            NotAllowedActionError("The default batch cannot be deleted.")
        )

        # Act
        response = test_client.delete(f"api/batches/batch/{batch.uid}")

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT
        assert "default" in response.json()["detail"]

    def test_delete_batch_a_worker_holds_is_refused(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
    ):
        # Arrange
        batch = batch.model_copy(update={"is_default": False})
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_raise(
            NotAllowedActionError("Cannot delete batch while it is searching")
        )

        # Act
        response = test_client.delete(f"api/batches/batch/{batch.uid}")

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT
        assert "searching" in response.json()["detail"]

    def test_delete_batch_is_scheduled(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
        scheduler: Scheduler,
    ):
        # Arrange
        batch = batch.model_copy(update={"is_default": False})
        deleting = batch.model_copy(update={"status": BatchStatus.DELETING})
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_return(deleting)

        # Act
        response = test_client.delete(f"api/batches/batch/{batch.uid}")

        # Assert
        assert response.status_code == HTTPStatus.OK
        assert response.json() == {"status": "scheduled"}
        decoy.verify(scheduler.delete_batch(deleting), times=1)

    @pytest.mark.parametrize("editable", [True, False])
    def test_a_remap_is_only_scheduled_where_the_project_can_be_edited(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
        scheduler: Scheduler,
        editable: bool,
    ):
        """Refused when asked for rather than by the task, which nobody
        would hear."""
        # Arrange
        batch.status = BatchStatus.METADATA_SEARCH_COMPLETE
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        if not editable:
            decoy.when(batch_service.assert_can_change(batch.uid)).then_raise(
                NotAllowedActionError("The project is view only")
            )

        # Act
        if editable:
            response = test_client.post(f"api/batches/batch/{batch.uid}/remap")
            assert response.status_code == HTTPStatus.OK
        else:
            with pytest.raises(NotAllowedActionError):
                test_client.post(f"api/batches/batch/{batch.uid}/remap")

        # Assert
        decoy.verify(
            scheduler.remap_batch_attributes(batch.uid),
            times=1 if editable else 0,
        )

    def test_a_remap_that_cannot_be_scheduled_says_so(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
        scheduler: Scheduler,
    ):
        # Arrange
        batch.status = BatchStatus.METADATA_SEARCH_COMPLETE
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(scheduler.remap_batch_attributes(batch.uid)).then_raise(
            RuntimeError("queue unavailable")
        )

        # Act
        response = test_client.post(f"api/batches/batch/{batch.uid}/remap")

        # Assert
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert "Failed to schedule the remap" in response.json()["detail"]

    def test_a_deletion_that_cannot_be_scheduled_says_so(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        batch_service: BatchService,
        scheduler: Scheduler,
    ):
        # Arrange
        batch = batch.model_copy(update={"is_default": False})
        deleting = batch.model_copy(update={"status": BatchStatus.DELETING})
        decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
        decoy.when(batch_service.set_as_deleting(batch.uid)).then_return(deleting)
        decoy.when(scheduler.delete_batch(deleting)).then_raise(
            RuntimeError("queue unavailable")
        )

        # Act
        response = test_client.delete(f"api/batches/batch/{batch.uid}")

        # Assert
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
        assert "Failed to schedule the deletion" in response.json()["detail"]

    def test_upload_valid(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_import_service: MetadataImportService,
    ):
        # Arrange
        decoy.when(metadata_import_service.search(batch.uid, Anything())).then_return(
            batch
        )

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}/uploadFile",
            files={
                "file": (
                    "test.json",
                    io.BytesIO(),
                    "application/json",
                )
            },
        )

        # Assert
        assert response.status_code == HTTPStatus.OK

    def test_upload_to_a_batch_that_cannot_be_searched(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_import_service: MetadataImportService,
    ):
        # Arrange
        decoy.when(metadata_import_service.search(batch.uid, Anything())).then_raise(
            NotAllowedActionError("Can only search non-started batches")
        )

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}/uploadFile",
            files={"file": ("test.json", io.BytesIO(), "application/json")},
        )

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT
        assert "non-started" in response.json()["detail"]

    def test_upload_of_a_document_that_cannot_be_read(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_import_service: MetadataImportService,
    ):
        # Arrange
        decoy.when(metadata_import_service.search(batch.uid, Anything())).then_raise(
            FileParseError("Row 3 gives no Case ID.")
        )

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}/uploadFile",
            files={"file": ("test.json", io.BytesIO(), "application/json")},
        )

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "Row 3" in response.json()["detail"]

    def test_upload_that_fails_for_another_reason_says_nothing_of_it(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_import_service: MetadataImportService,
    ):
        # Arrange
        decoy.when(metadata_import_service.search(batch.uid, Anything())).then_raise(
            ValueError("patient 19801231-1234 is not in the cohort")
        )

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}/uploadFile",
            files={"file": ("test.json", io.BytesIO(), "application/json")},
        )

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert "19801231-1234" not in response.json()["detail"]

    def test_upload_no_file(
        self,
        test_client: TestClient,
        batch: Batch,
    ):
        # Arrange

        # Act
        response = test_client.post(
            f"api/batches/batch/{batch.uid}/uploadFile",
            data={},
            headers={"Content-Type": "multipart/form-data"},
        )

        # Assert
        assert response.status_code == HTTPStatus.BAD_REQUEST

    def test_pre_process_valid(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        image_pipeline_service: ImagePipelineService,
    ):
        # Arrange
        decoy.when(image_pipeline_service.pre_process_batch(batch.uid)).then_return(
            batch
        )

        # Act
        response = test_client.post(f"api/batches/batch/{batch.uid}/pre_process")

        # Assert
        assert response.status_code == HTTPStatus.OK

    def test_pre_process_fail(
        self,
        decoy: Decoy,
        test_client: TestClient,
        image_pipeline_service: ImagePipelineService,
    ):
        # Arrange
        uid = uuid4()
        decoy.when(image_pipeline_service.pre_process_batch(uid)).then_return(None)

        # Act
        response = test_client.post(f"/api/batches/batch/{uid}/pre_process")
        # Assert
        assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.unittest
class TestExportAlone:
    @pytest.mark.parametrize(
        ("path", "method"), [("store", "store_batch"), ("export", "export_batch")]
    )
    def test_a_batch_is_stored_and_exported_on_its_own(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_export_service: MetadataExportService,
        path: str,
        method: str,
    ):
        # Arrange
        decoy.when(getattr(metadata_export_service, method)(batch.uid)).then_return(
            batch
        )

        # Act
        response = test_client.post(f"api/batches/batch/{batch.uid}/{path}")

        # Assert
        assert response.status_code == HTTPStatus.OK

    @pytest.mark.parametrize(
        ("path", "method"), [("store", "store_batch"), ("export", "export_batch")]
    )
    def test_a_batch_refused_is_refused_with_why(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_export_service: MetadataExportService,
        path: str,
        method: str,
    ):
        # Arrange
        decoy.when(getattr(metadata_export_service, method)(batch.uid)).then_raise(
            NotAllowedActionError("A case of it has a specimen in another batch.")
        )

        # Act
        response = test_client.post(f"api/batches/batch/{batch.uid}/{path}")

        # Assert
        assert response.status_code == HTTPStatus.CONFLICT
        assert "specimen in another batch" in response.json()["detail"]

    def test_a_store_that_cannot_be_queued_is_an_error(
        self,
        decoy: Decoy,
        test_client: TestClient,
        batch: Batch,
        metadata_export_service: MetadataExportService,
    ):
        # Arrange
        decoy.when(metadata_export_service.store_batch(batch.uid)).then_raise(
            ConnectionError("Queue unreachable")
        )

        # Act
        response = test_client.post(f"api/batches/batch/{batch.uid}/store")

        # Assert
        assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
