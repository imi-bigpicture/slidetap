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

"""The commands that take a project or a batch through its steps, with the
services decoys: the steps queue work, and the test database has no queue."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from decoy import Decoy, matchers
from dishka import Container

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import main
from slidetap.external_interfaces import FileParseError
from slidetap.model import (
    Batch,
    BatchCreate,
    BatchStatus,
    File,
    ImageStatus,
    MissingPseudonymsError,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectNotCompletedError,
    ProjectStatus,
    RootSchema,
    RootSchemaIndex,
)
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
)
from slidetap.services import (
    BatchService,
    ItemService,
    ProjectService,
    SchemaService,
)

pytestmark = pytest.mark.unittest


@pytest.fixture
def batch_service(decoy: Decoy) -> BatchService:
    return decoy.mock(cls=BatchService)


@pytest.fixture
def project_service(decoy: Decoy) -> ProjectService:
    return decoy.mock(cls=ProjectService)


@pytest.fixture
def metadata_import_service(decoy: Decoy) -> MetadataImportService:
    return decoy.mock(cls=MetadataImportService)


@pytest.fixture
def metadata_export_service(decoy: Decoy) -> MetadataExportService:
    return decoy.mock(cls=MetadataExportService)


@pytest.fixture
def image_pipeline_service(decoy: Decoy) -> ImagePipelineService:
    return decoy.mock(cls=ImagePipelineService)


@pytest.fixture
def deletion_service(decoy: Decoy) -> DeletionService:
    return decoy.mock(cls=DeletionService)


@pytest.fixture
def item_service(decoy: Decoy) -> ItemService:
    return decoy.mock(cls=ItemService)


@pytest.fixture
def schema_service(decoy: Decoy) -> SchemaService:
    return decoy.mock(cls=SchemaService)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting asks again at once."""
    monkeypatch.setattr("slidetap.cli.wait.INTERVAL", 0)


@pytest.fixture
def opened_with_queue(
    decoy: Decoy,
    batch_service: BatchService,
    project_service: ProjectService,
    metadata_import_service: MetadataImportService,
    metadata_export_service: MetadataExportService,
    image_pipeline_service: ImagePipelineService,
    deletion_service: DeletionService,
    item_service: ItemService,
    schema_service: SchemaService,
    monkeypatch: pytest.MonkeyPatch,
) -> list[bool]:
    """The application's container, a decoy giving the services. Records
    whether each command opened it with the queue."""
    container = decoy.mock(cls=Container)
    services = {
        BatchService: batch_service,
        ProjectService: project_service,
        MetadataImportService: metadata_import_service,
        MetadataExportService: metadata_export_service,
        ImagePipelineService: image_pipeline_service,
        DeletionService: deletion_service,
        ItemService: item_service,
        SchemaService: schema_service,
    }
    for service_type, service in services.items():
        decoy.when(container.get(service_type)).then_return(service)
    opened: list[bool] = []

    @contextmanager
    def open_container(
        db_uri: str = "", with_queue: bool = False
    ) -> Iterator[Container]:
        opened.append(with_queue)
        yield container

    monkeypatch.setattr(ApplicationContainer, "open", open_container)
    return opened


@pytest.fixture
def known_batch(decoy: Decoy, batch_service: BatchService, batch: Batch) -> Batch:
    """The batch, which the batch service finds."""
    decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
    return batch


@pytest.fixture
def known_project(
    decoy: Decoy, project_service: ProjectService, project: Project
) -> Project:
    """The project, which the project service finds."""
    decoy.when(project_service.get_optional(project.uid)).then_return(project)
    return project


def in_status(batch: Batch, status: BatchStatus) -> Batch:
    return batch.model_copy(update={"status": status})


def run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    """Run the ``slidetap`` command and return its exit code and output."""
    exit_code = main(list(arguments))
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


class TestBatchCreate:
    def test_creates_the_batch_without_the_queue(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        known_project: Project,
        batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            batch_service.create(
                BatchCreate(name="Re-scans", project_uid=known_project.uid)
            )
        ).then_return(batch)

        # Act
        exit_code, out, _ = run(
            capsys, "batch", "create", "Re-scans", "--project", str(known_project.uid)
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert str(batch.uid) in out
        assert opened_with_queue == [False]

    def test_an_unknown_project_fails(
        self,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        unknown = uuid4()

        # Act
        exit_code, _, err = run(
            capsys, "batch", "create", "Re-scans", "--project", str(unknown)
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: No project {unknown}.\n"


class TestBatchSearch:
    @pytest.fixture
    def searched_files(
        self,
        decoy: Decoy,
        metadata_import_service: MetadataImportService,
        known_batch: Batch,
    ) -> list[tuple[str, str, bytes]]:
        """The name, content type and content of every file searched with."""
        searched: list[tuple[str, str, bytes]] = []

        def search(batch_uid: UUID, file: File) -> Batch:
            searched.append((file.filename, file.content_type, file.stream.read()))
            return in_status(known_batch, BatchStatus.METADATA_SEARCHING)

        decoy.when(
            metadata_import_service.search(known_batch.uid, matchers.Anything())
        ).then_do(search)
        return searched

    @pytest.mark.parametrize(
        ["filename", "content_type"],
        [
            ("cases.json", "application/json"),
            ("cases.csv", "text/csv"),
            (
                "cases.XLSX",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        ],
    )
    def test_searches_with_the_content_type_of_the_extension(
        self,
        known_batch: Batch,
        searched_files: list[tuple[str, str, bytes]],
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        filename: str,
        content_type: str,
    ):
        # Arrange
        path = tmp_path / filename
        path.write_bytes(b"criteria")

        # Act
        exit_code, out, _ = run(
            capsys, "batch", "search", str(known_batch.uid), str(path)
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert searched_files == [(filename, content_type, b"criteria")]
        assert "metadata_searching" in out
        assert opened_with_queue == [True]

    def test_the_content_type_can_be_given(
        self,
        known_batch: Batch,
        searched_files: list[tuple[str, str, bytes]],
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        path = tmp_path / "cases.txt"
        path.write_bytes(b"criteria")

        # Act
        exit_code, _, _ = run(
            capsys,
            "batch",
            "search",
            str(known_batch.uid),
            str(path),
            "--content-type",
            "text/csv",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert searched_files == [("cases.txt", "text/csv", b"criteria")]

    def test_searching_again_needs_yes(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        metadata_import_service: MetadataImportService,
        batch: Batch,
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        searched = in_status(batch, BatchStatus.METADATA_SEARCH_COMPLETE)
        decoy.when(batch_service.get_optional(batch.uid)).then_return(searched)
        path = tmp_path / "cases.json"
        path.write_bytes(b"{}")

        # Act
        exit_code, _, err = run(capsys, "batch", "search", str(batch.uid), str(path))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            "Error: Searching batch batch name again clears out what it holds. "
            "Pass --yes to go ahead.\n"
        )
        decoy.verify(
            metadata_import_service.search(matchers.Anything(), matchers.Anything()),
            times=0,
        )

    def test_searching_again_with_yes_searches(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        metadata_import_service: MetadataImportService,
        batch: Batch,
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        searched = in_status(batch, BatchStatus.METADATA_SEARCH_COMPLETE)
        decoy.when(batch_service.get_optional(batch.uid)).then_return(searched)
        decoy.when(
            metadata_import_service.search(batch.uid, matchers.Anything())
        ).then_return(in_status(batch, BatchStatus.METADATA_SEARCHING))
        path = tmp_path / "cases.json"
        path.write_bytes(b"{}")

        # Act
        exit_code, _, _ = run(
            capsys, "batch", "search", str(batch.uid), str(path), "--yes"
        )

        # Assert
        assert exit_code == ExitCode.OK

    def test_a_file_the_importer_cannot_read_fails(
        self,
        decoy: Decoy,
        metadata_import_service: MetadataImportService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            metadata_import_service.search(known_batch.uid, matchers.Anything())
        ).then_raise(FileParseError("Expected JSON file, got text/csv."))
        path = tmp_path / "cases.csv"
        path.write_bytes(b"case")

        # Act
        exit_code, _, err = run(
            capsys, "batch", "search", str(known_batch.uid), str(path)
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            "Error: Could not read the file: Expected JSON file, got text/csv.\n"
        )

    def test_a_search_that_could_not_be_queued_fails(
        self,
        decoy: Decoy,
        metadata_import_service: MetadataImportService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        failed = known_batch.model_copy(
            update={
                "status": BatchStatus.FAILED,
                "status_message": "Failed to start metadata search: no queue",
            }
        )
        decoy.when(
            metadata_import_service.search(known_batch.uid, matchers.Anything())
        ).then_return(failed)
        path = tmp_path / "cases.json"
        path.write_bytes(b"{}")

        # Act
        exit_code, out, err = run(
            capsys, "batch", "search", str(known_batch.uid), str(path)
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert "Failed to start metadata search: no queue" in out
        assert err == "Error: Batch batch name failed, see its status message.\n"

    def test_a_missing_file_is_a_usage_error(
        self,
        known_batch: Batch,
        opened_with_queue: list[bool],
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ):
        # Act
        exit_code, _, _ = run(
            capsys,
            "batch",
            "search",
            str(known_batch.uid),
            str(tmp_path / "missing.json"),
        )

        # Assert
        assert exit_code == ExitCode.USAGE
        assert opened_with_queue == []


class TestBatchSteps:
    @pytest.mark.parametrize(
        ["command", "status"],
        [
            ("pre-process", BatchStatus.IMAGE_PRE_PROCESSING),
            ("process", BatchStatus.IMAGE_POST_PROCESSING),
        ],
    )
    def test_processing_queues_the_images(
        self,
        decoy: Decoy,
        image_pipeline_service: ImagePipelineService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
        command: str,
        status: BatchStatus,
    ):
        # Arrange
        decoy.when(
            image_pipeline_service.pre_process_batch(known_batch.uid)
        ).then_return(in_status(known_batch, BatchStatus.IMAGE_PRE_PROCESSING))
        decoy.when(image_pipeline_service.export(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.IMAGE_POST_PROCESSING)
        )

        # Act
        exit_code, out, _ = run(
            capsys, "batch", command, str(known_batch.uid), "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["status"] == status.value
        assert opened_with_queue == [True]

    @pytest.mark.parametrize(
        ["command", "status"],
        [
            ("lock", BatchStatus.LOCKED),
            ("reopen", BatchStatus.IMAGE_POST_PROCESSING_COMPLETE),
        ],
    )
    def test_locking_and_reopening_need_no_queue(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
        command: str,
        status: BatchStatus,
    ):
        # Arrange
        decoy.when(batch_service.set_as_locked(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.LOCKED)
        )
        decoy.when(batch_service.reopen(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.IMAGE_POST_PROCESSING_COMPLETE)
        )

        # Act
        exit_code, out, _ = run(
            capsys, "batch", command, str(known_batch.uid), "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["status"] == status.value
        assert opened_with_queue == [False]

    def test_a_refused_lock_is_refused(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(batch_service.set_as_locked(known_batch.uid)).then_raise(
            NotAllowedActionError("The batch has invalid items.")
        )

        # Act
        exit_code, _, err = run(capsys, "batch", "lock", str(known_batch.uid))

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert err == "Refused: The batch has invalid items.\n"

    @pytest.mark.parametrize(
        ["command", "status"],
        [("store", BatchStatus.IMAGE_STORING), ("export", BatchStatus.EXPORTING)],
    )
    def test_storing_and_exporting_alone_queue_the_batch(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
        command: str,
        status: BatchStatus,
    ):
        # Arrange
        decoy.when(metadata_export_service.store_batch(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.IMAGE_STORING)
        )
        decoy.when(metadata_export_service.export_batch(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.EXPORTING)
        )

        # Act
        exit_code, out, _ = run(
            capsys, "batch", command, str(known_batch.uid), "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["status"] == status.value
        assert opened_with_queue == [True]

    def test_a_batch_the_application_will_not_export_alone_is_refused(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(metadata_export_service.store_batch(known_batch.uid)).then_raise(
            NotAllowedActionError("A batch cannot be exported on its own.")
        )

        # Act
        exit_code, _, _ = run(capsys, "batch", "store", str(known_batch.uid))

        # Assert
        assert exit_code == ExitCode.REFUSED

    @pytest.mark.parametrize(
        "command",
        [
            ["pre-process"],
            ["process"],
            ["lock"],
            ["reopen"],
            ["store"],
            ["export"],
            ["delete", "--yes"],
        ],
    )
    def test_an_unknown_batch_fails(
        self,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
        command: list[str],
    ):
        # Arrange
        unknown = uuid4()

        # Act
        exit_code, _, err = run(
            capsys, "batch", *command[:1], str(unknown), *command[1:]
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: No batch {unknown}.\n"


class TestBatchDelete:
    def test_deleting_needs_yes(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Act
        exit_code, _, err = run(capsys, "batch", "delete", str(known_batch.uid))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            "Error: Deleting batch batch name removes it and what it holds. "
            "Pass --yes to go ahead.\n"
        )
        decoy.verify(deletion_service.delete_batch(matchers.Anything()), times=0)

    def test_deleting_with_yes_queues_the_deletion(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(deletion_service.delete_batch(known_batch.uid)).then_return(
            in_status(known_batch, BatchStatus.DELETING)
        )

        # Act
        exit_code, out, _ = run(
            capsys, "batch", "delete", str(known_batch.uid), "--yes"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert "deleting" in out
        assert opened_with_queue == [True]


class TestProjectSteps:
    def test_create_creates_the_project(
        self,
        decoy: Decoy,
        metadata_import_service: MetadataImportService,
        project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(metadata_import_service.create_project("Skin study")).then_return(
            project
        )

        # Act
        exit_code, out, _ = run(capsys, "project", "create", "Skin study", "--json")

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["uid"] == str(project.uid)
        assert opened_with_queue == [True]

    def test_complete_stores_the_project(
        self,
        decoy: Decoy,
        image_pipeline_service: ImagePipelineService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            image_pipeline_service.complete_project(known_project.uid)
        ).then_return(known_project)

        # Act
        exit_code, out, _ = run(capsys, "project", "complete", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.OK
        assert str(known_project.uid) in out

    def test_completing_an_uncurated_project_is_refused(
        self,
        decoy: Decoy,
        image_pipeline_service: ImagePipelineService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            image_pipeline_service.complete_project(known_project.uid)
        ).then_raise(ProjectNotCompletedError(known_project.uid))

        # Act
        exit_code, _, err = run(capsys, "project", "complete", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert err.startswith("Refused: Can only complete a project")

    def test_exporting_without_pseudonyms_is_refused(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            metadata_export_service.export_project(known_project.uid)
        ).then_raise(MissingPseudonymsError(2))

        # Act
        exit_code, _, err = run(capsys, "project", "export", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert err.startswith("Refused: 2 items to export have no pseudonym.")

    def test_a_project_gone_while_asked_fails(
        self,
        decoy: Decoy,
        metadata_export_service: MetadataExportService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            metadata_export_service.export_project(known_project.uid)
        ).then_raise(NotFoundError(f"Project {known_project.uid} not found."))

        # Act
        exit_code, _, err = run(capsys, "project", "export", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: Project {known_project.uid} not found.\n"

    @pytest.mark.parametrize("command", ["complete", "export"])
    def test_an_unknown_project_fails(
        self,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
        command: str,
    ):
        # Arrange
        unknown = uuid4()

        # Act
        exit_code, _, err = run(capsys, "project", command, str(unknown))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: No project {unknown}.\n"

    def test_deleting_needs_yes(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Act
        exit_code, _, err = run(capsys, "project", "delete", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert "Pass --yes to go ahead." in err
        decoy.verify(deletion_service.delete_project(matchers.Anything()), times=0)

    def test_deleting_with_yes_queues_the_deletion(
        self,
        decoy: Decoy,
        deletion_service: DeletionService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(deletion_service.delete_project(known_project.uid)).then_return(
            known_project
        )

        # Act
        exit_code, _, _ = run(
            capsys, "project", "delete", str(known_project.uid), "--yes"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert opened_with_queue == [True]


class TestWait:
    @pytest.fixture
    def failed_images(
        self,
        decoy: Decoy,
        project_service: ProjectService,
        schema_service: SchemaService,
        item_service: ItemService,
        project: Project,
        schema: RootSchema,
    ) -> dict[ImageStatus, int]:
        """How many images of the batch are in each status, none unless set."""
        decoy.when(project_service.get(project.uid)).then_return(project)
        root = decoy.mock(cls=RootSchemaIndex)
        decoy.when(root.images).then_return(schema.images)
        decoy.when(schema_service.root_of_dataset(project.dataset_uid)).then_return(
            root
        )
        counts: dict[ImageStatus, int] = {}

        def count(
            schema_uid: UUID,
            dataset_uid: UUID,
            batch_uid: UUID,
            status_filter: list[ImageStatus],
        ) -> int:
            return sum(counts.get(status, 0) for status in status_filter)

        decoy.when(
            item_service.get_count_for_schema(
                matchers.Anything(),
                matchers.Anything(),
                matchers.Anything(),
                status_filter=matchers.Anything(),
            )
        ).then_do(count)
        return counts

    @pytest.mark.usefixtures("failed_images")
    def test_process_waits_until_the_images_are_processed(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        image_pipeline_service: ImagePipelineService,
        batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        processing = in_status(batch, BatchStatus.IMAGE_POST_PROCESSING)
        decoy.when(batch_service.get_optional(batch.uid)).then_return(
            in_status(batch, BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE),
            processing,
            processing,
            in_status(batch, BatchStatus.IMAGE_POST_PROCESSING_COMPLETE),
        )
        decoy.when(image_pipeline_service.export(batch.uid)).then_return(processing)

        # Act
        exit_code, out, err = run(
            capsys, "batch", "process", str(batch.uid), "--wait", "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert (
            json.loads(out)["status"]
            == BatchStatus.IMAGE_POST_PROCESSING_COMPLETE.value
        )
        assert err == "Waiting for batch batch name...\n"

    def test_images_that_failed_fail_the_command(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        image_pipeline_service: ImagePipelineService,
        batch: Batch,
        failed_images: dict[ImageStatus, int],
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        failed_images[ImageStatus.POST_PROCESSING_FAILED] = 2
        failed_images[ImageStatus.DOWNLOADING_FAILED] = 1
        decoy.when(batch_service.get_optional(batch.uid)).then_return(
            in_status(batch, BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE),
            in_status(batch, BatchStatus.IMAGE_POST_PROCESSING_COMPLETE),
        )
        decoy.when(image_pipeline_service.export(batch.uid)).then_return(
            in_status(batch, BatchStatus.IMAGE_POST_PROCESSING)
        )

        # Act
        exit_code, _, err = run(capsys, "batch", "process", str(batch.uid), "--wait")

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            "Error: Batch batch name: 3 images failed: downloading_failed 1, "
            "post_processing_failed 2.\n"
        )

    def test_delete_waits_until_the_batch_is_gone(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        deletion_service: DeletionService,
        batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        deleting = in_status(batch, BatchStatus.DELETING)
        decoy.when(batch_service.get_optional(batch.uid)).then_return(
            batch, deleting, None
        )
        decoy.when(deletion_service.delete_batch(batch.uid)).then_return(deleting)

        # Act
        exit_code, out, _ = run(
            capsys, "batch", "delete", str(batch.uid), "--yes", "--wait"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert out == "Batch batch name is deleted.\n"

    def test_running_past_the_timeout_times_out(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        metadata_export_service: MetadataExportService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        storing = in_status(known_batch, BatchStatus.IMAGE_STORING)
        decoy.when(batch_service.get_optional(known_batch.uid)).then_return(
            known_batch, storing
        )
        decoy.when(metadata_export_service.store_batch(known_batch.uid)).then_return(
            storing
        )

        # Act
        exit_code, out, err = run(
            capsys,
            "batch",
            "store",
            str(known_batch.uid),
            "--wait",
            "--timeout",
            "0",
        )

        # Assert
        assert exit_code == ExitCode.TIMED_OUT
        assert out == ""
        assert err.endswith(
            "Error: Batch batch name is still running after 0 seconds. "
            "It goes on in the background.\n"
        )

    def test_a_timeout_without_wait_is_a_usage_error(
        self,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Act
        exit_code, _, err = run(
            capsys, "batch", "process", str(known_batch.uid), "--timeout", "5"
        )

        # Assert
        assert exit_code == ExitCode.USAGE
        assert err == "Error: --timeout needs --wait.\n"
        assert opened_with_queue == []

    @pytest.mark.usefixtures("failed_images")
    def test_complete_waits_until_every_batch_is_stored(
        self,
        decoy: Decoy,
        project_service: ProjectService,
        batch_service: BatchService,
        image_pipeline_service: ImagePipelineService,
        known_project: Project,
        batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(batch_service.get_all(project_uid=known_project.uid)).then_return(
            [in_status(batch, BatchStatus.IMAGE_STORING)],
            [in_status(batch, BatchStatus.COMPLETED)],
        )
        decoy.when(
            image_pipeline_service.complete_project(known_project.uid)
        ).then_return(known_project)

        # Act
        exit_code, out, _ = run(
            capsys, "project", "complete", str(known_project.uid), "--wait"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert str(known_project.uid) in out

    @pytest.mark.usefixtures("failed_images")
    def test_a_batch_that_failed_fails_the_project(
        self,
        decoy: Decoy,
        batch_service: BatchService,
        image_pipeline_service: ImagePipelineService,
        known_project: Project,
        batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(batch_service.get_all(project_uid=known_project.uid)).then_return(
            [in_status(batch, BatchStatus.FAILED)]
        )
        decoy.when(
            image_pipeline_service.complete_project(known_project.uid)
        ).then_return(known_project)

        # Act
        exit_code, _, err = run(
            capsys, "project", "complete", str(known_project.uid), "--wait"
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            f"Error: Project {known_project.name}: batches failed: batch name.\n"
        )

    def test_project_delete_waits_until_the_project_is_gone(
        self,
        decoy: Decoy,
        project_service: ProjectService,
        batch_service: BatchService,
        deletion_service: DeletionService,
        project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        deleting = project.model_copy(update={"status": ProjectStatus.DELETING})
        decoy.when(project_service.get_optional(project.uid)).then_return(
            project, deleting, None
        )
        decoy.when(batch_service.get_all(project_uid=project.uid)).then_return([])
        decoy.when(deletion_service.delete_project(project.uid)).then_return(deleting)

        # Act
        exit_code, out, _ = run(
            capsys, "project", "delete", str(project.uid), "--yes", "--wait", "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert out == "null\n"
