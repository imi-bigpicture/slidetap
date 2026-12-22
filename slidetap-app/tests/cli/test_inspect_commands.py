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

"""``slidetap project``, ``batch`` and ``item``, from the container of the
application named by SLIDETAP_TASK_APP to a stored project."""

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from slidetap_example import ExampleSchema

from slidetap.cli.batch import BatchStatusName
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import main
from slidetap.database import DatabaseImage
from slidetap.model import BatchCreate, BatchStatus, Dataset, ImageFormat, Project
from slidetap.services import DatabaseService

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def application(
    database_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The example application on the test's database and in a storage folder
    of the test, with an empty configuration."""
    config = tmp_path / "config.yaml"
    config.write_text("{}")
    monkeypatch.setenv("SLIDETAP_CONFIG_FILE", str(config))
    monkeypatch.setenv("SLIDETAP_TASK_APP", "tests.cli")
    monkeypatch.setenv("SLIDETAP_DBURI", database_uri)
    monkeypatch.setenv("SLIDETAP_STORAGE", str(tmp_path / "storage"))


@pytest.fixture()
def batch_uid(
    stored_database_service: DatabaseService, dataset: Dataset, project: Project
) -> UUID:
    with stored_database_service.get_session() as session:
        stored_database_service.add_dataset(session, dataset)
        stored_database_service.add_project(session, project)
        batch = stored_database_service.add_batch(
            session, BatchCreate(name="first batch", project_uid=project.uid)
        )
        session.commit()
        return batch.uid


@pytest.fixture()
def image_uid(
    stored_database_service: DatabaseService,
    schema: ExampleSchema,
    dataset: Dataset,
    batch_uid: UUID,
) -> UUID:
    with stored_database_service.get_session() as session:
        image = DatabaseImage(
            dataset.uid,
            batch_uid,
            schema.image_schema_uid,
            "image identifier",
            ImageFormat.DICOM_WSI,
        )
        session.add(image)
        session.commit()
        return image.uid


def run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    """Run the ``slidetap`` command and return its exit code and output."""
    exit_code = main(list(arguments))
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


@pytest.mark.usefixtures("batch_uid")
def test_project_list_lists_the_project(
    project: Project, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, out, _ = run(capsys, "project", "list")

    # Assert
    assert exit_code == ExitCode.OK
    assert str(project.uid) in out
    assert "project name" in out


def test_project_show_gives_the_project_and_its_batches_as_json(
    project: Project, batch_uid: UUID, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, out, _ = run(capsys, "project", "show", str(project.uid), "--json")

    # Assert
    assert exit_code == ExitCode.OK
    shown = json.loads(out)
    assert shown["project"]["uid"] == str(project.uid)
    assert [batch["uid"] for batch in shown["batches"]] == [str(batch_uid)]


def test_batch_list_filters_by_status(
    batch_uid: UUID, capsys: pytest.CaptureFixture[str]
):
    # Act
    _, initialized, _ = run(capsys, "batch", "list", "--status", "Initialized")
    _, locked, _ = run(capsys, "batch", "list", "--status", "locked")

    # Assert
    assert str(batch_uid) in initialized
    assert locked == "None.\n"


def test_batch_list_refuses_an_unknown_status(capsys: pytest.CaptureFixture[str]):
    # Act
    exit_code, _, err = run(capsys, "batch", "list", "--status", "lost")

    # Assert
    assert exit_code == ExitCode.USAGE
    assert "'lost' is not one of" in err


@pytest.mark.usefixtures("image_uid")
def test_batch_show_counts_the_items_and_images_by_status(
    schema: ExampleSchema, batch_uid: UUID, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, out, _ = run(capsys, "batch", "show", str(batch_uid), "--json")

    # Assert
    assert exit_code == ExitCode.OK
    shown = json.loads(out)
    assert shown["batch"]["name"] == "first batch"
    image_name = schema.images[schema.image_schema_uid].display_name
    counts = {count["schemaName"]: count for count in shown["items"]}
    assert counts[image_name]["total"] == 1
    assert counts[image_name]["imagesByStatus"] == {"not_started": 1}
    assert counts["Slide"]["total"] == 0
    assert counts["Slide"]["imagesByStatus"] is None


def test_item_show_gives_an_image(
    image_uid: UUID, schema: ExampleSchema, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, out, _ = run(capsys, "item", "show", str(image_uid))

    # Assert
    assert exit_code == ExitCode.OK
    assert "image identifier" in out
    assert schema.images[schema.image_schema_uid].display_name in out
    assert "not_started" in out


@pytest.mark.parametrize("group", ["project", "batch", "item"])
def test_an_unknown_uid_fails_without_a_traceback(
    group: str, capsys: pytest.CaptureFixture[str]
):
    # Arrange
    unknown = uuid4()

    # Act
    exit_code, _, err = run(capsys, group, "show", str(unknown))

    # Assert
    assert exit_code == ExitCode.FAILED
    assert err == f"Error: No {group} {unknown}.\n"


def test_a_malformed_uid_is_a_usage_error(capsys: pytest.CaptureFixture[str]):
    # Act
    exit_code, _, _ = run(capsys, "project", "show", "not-a-uid")

    # Assert
    assert exit_code == ExitCode.USAGE


def test_every_batch_status_has_a_name():
    # Assert
    assert [name.status for name in BatchStatusName] == list(BatchStatus)


def test_batch_create_creates_a_batch_in_the_project(
    project: Project, batch_uid: UUID, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, out, _ = run(
        capsys, "batch", "create", "Re-scans", "--project", str(project.uid), "--json"
    )
    _, listed, _ = run(capsys, "batch", "list", "--project", str(project.uid))

    # Assert
    assert exit_code == ExitCode.OK
    created = json.loads(out)
    assert created["name"] == "Re-scans"
    assert created["uid"] in listed


def test_batch_lock_refuses_a_batch_not_curated(
    batch_uid: UUID, capsys: pytest.CaptureFixture[str]
):
    # Act
    exit_code, _, err = run(capsys, "batch", "lock", str(batch_uid))

    # Assert
    assert exit_code == ExitCode.REFUSED
    assert err.startswith("Refused: ")
