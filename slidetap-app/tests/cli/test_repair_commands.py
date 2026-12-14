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

"""The commands that remap and migrate a project, and list stale mappings, with
the services decoys: remapping and migrating queue work, and the test database
has no queue."""

import datetime
import json
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID, uuid4

import pytest
from decoy import Decoy, matchers
from dishka import Container

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import main
from slidetap.model import (
    AttributeMigrationIssue,
    Batch,
    BatchStatus,
    EntityMigrationIssues,
    Mapper,
    MappingItem,
    MigrationStatus,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectMigration,
    ProjectStatus,
    StringAttribute,
)
from slidetap.orchestration import ProjectRemap, RemapService, SchemaMigrationService
from slidetap.services import (
    BatchService,
    MapperService,
    MigrationService,
    ProjectService,
)

pytestmark = pytest.mark.unittest


@pytest.fixture
def batch_service(decoy: Decoy) -> BatchService:
    return decoy.mock(cls=BatchService)


@pytest.fixture
def project_service(decoy: Decoy) -> ProjectService:
    return decoy.mock(cls=ProjectService)


@pytest.fixture
def remap_service(decoy: Decoy) -> RemapService:
    return decoy.mock(cls=RemapService)


@pytest.fixture
def migration_service(decoy: Decoy) -> MigrationService:
    return decoy.mock(cls=MigrationService)


@pytest.fixture
def schema_migration_service(decoy: Decoy) -> SchemaMigrationService:
    return decoy.mock(cls=SchemaMigrationService)


@pytest.fixture
def mapper_service(decoy: Decoy) -> MapperService:
    return decoy.mock(cls=MapperService)


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Waiting asks again at once."""
    monkeypatch.setattr("slidetap.cli.wait.INTERVAL", 0)


@pytest.fixture
def opened_with_queue(
    decoy: Decoy,
    batch_service: BatchService,
    project_service: ProjectService,
    remap_service: RemapService,
    migration_service: MigrationService,
    schema_migration_service: SchemaMigrationService,
    mapper_service: MapperService,
    monkeypatch: pytest.MonkeyPatch,
) -> list[bool]:
    """The application's container, a decoy giving the services. Records
    whether each command opened it with the queue."""
    container = decoy.mock(cls=Container)
    services = {
        BatchService: batch_service,
        ProjectService: project_service,
        RemapService: remap_service,
        MigrationService: migration_service,
        SchemaMigrationService: schema_migration_service,
        MapperService: mapper_service,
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
    """The batch, searched, which the batch service finds."""
    batch = batch.model_copy(update={"status": BatchStatus.METADATA_SEARCH_COMPLETE})
    decoy.when(batch_service.get_optional(batch.uid)).then_return(batch)
    return batch


@pytest.fixture
def known_project(
    decoy: Decoy, project_service: ProjectService, project: Project
) -> Project:
    """The project, which the project service finds."""
    decoy.when(project_service.get_optional(project.uid)).then_return(project)
    return project


def run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    """Run the ``slidetap`` command and return its exit code and output."""
    exit_code = main(list(arguments))
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def named_batch(project: Project, name: str, status: BatchStatus) -> Batch:
    return Batch(
        uid=uuid4(),
        name=name,
        status=status,
        project_uid=project.uid,
        is_default=False,
        created=datetime.datetime(2021, 1, 1),
    )


def migration_of(
    project: Project,
    status: MigrationStatus,
    issues: list[EntityMigrationIssues] | None = None,
) -> ProjectMigration:
    return ProjectMigration(
        project_uid=project.uid,
        source_root_schema_uid=project.root_schema_uid,
        target_root_schema_uid=uuid4(),
        previous_project_status=ProjectStatus.IN_PROGRESS,
        status=status,
        error="planning broke" if status == MigrationStatus.FAILED else None,
        created=datetime.datetime(2026, 1, 1),
        updated=datetime.datetime(2026, 1, 1),
        issues=issues or [],
    )


class TestBatchRemap:
    def test_queues_the_remap_with_the_queue(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(remap_service.remap_batch(known_batch.uid)).then_return(known_batch)

        # Act
        exit_code, out, _ = run(capsys, "batch", "remap", str(known_batch.uid))

        # Assert
        assert exit_code == ExitCode.OK
        assert out == "Remap of batch batch name queued.\n"
        assert opened_with_queue == [True]

    def test_a_refused_remap_is_refused(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(remap_service.remap_batch(known_batch.uid)).then_raise(
            NotAllowedActionError(
                "Batch batch name is not remapped while locked: only a batch "
                "that is searched, pre-processed or processed is."
            )
        )

        # Act
        exit_code, _, err = run(capsys, "batch", "remap", str(known_batch.uid))

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert err.startswith("Refused: Batch batch name is not remapped while locked")

    def test_an_unknown_batch_is_an_error(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        batch_service: BatchService,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        uid = uuid4()
        decoy.when(batch_service.get_optional(uid)).then_return(None)

        # Act
        exit_code, _, err = run(capsys, "batch", "remap", str(uid))

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: No batch {uid}.\n"
        decoy.verify(remap_service.remap_batch(matchers.Anything()), times=0)

    def test_waits_until_the_remap_is_done(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(remap_service.remap_batch(known_batch.uid)).then_return(known_batch)
        decoy.when(remap_service.remapping_is_queued(known_batch.uid)).then_return(
            True, True, False
        )
        decoy.when(remap_service.remapping_failed(known_batch.uid)).then_return(False)

        # Act
        exit_code, _, err = run(
            capsys, "batch", "remap", str(known_batch.uid), "--wait"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert err == "Waiting for the remap of batch batch name...\n"

    def test_a_remap_that_failed_fails_the_command(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_batch: Batch,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(remap_service.remap_batch(known_batch.uid)).then_return(known_batch)
        decoy.when(remap_service.remapping_is_queued(known_batch.uid)).then_return(
            False
        )
        decoy.when(remap_service.remapping_failed(known_batch.uid)).then_return(True)

        # Act
        exit_code, _, err = run(
            capsys, "batch", "remap", str(known_batch.uid), "--wait"
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == (
            "Error: Remapping failed for batches batch name, see slidetap task "
            "list --status failed.\n"
        )


class TestProjectRemap:
    def test_lists_the_batches_queued_and_those_skipped(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        searched = named_batch(
            known_project, "searched", BatchStatus.METADATA_SEARCH_COMPLETE
        )
        locked = named_batch(known_project, "locked", BatchStatus.LOCKED)
        decoy.when(remap_service.remap_project(known_project.uid)).then_return(
            ProjectRemap(queued=[searched], skipped=[locked])
        )

        # Act
        exit_code, out, _ = run(
            capsys, "project", "remap", str(known_project.uid), "--json"
        )

        # Assert
        assert exit_code == ExitCode.OK
        printed = json.loads(out)
        assert [batch["name"] for batch in printed["queued"]] == ["searched"]
        assert [batch["name"] for batch in printed["skipped"]] == ["locked"]
        assert opened_with_queue == [True]

    def test_says_that_skipped_batches_are_left_as_they_are(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        locked = named_batch(known_project, "locked", BatchStatus.LOCKED)
        decoy.when(remap_service.remap_project(known_project.uid)).then_return(
            ProjectRemap(queued=[], skipped=[locked])
        )

        # Act
        exit_code, out, _ = run(capsys, "project", "remap", str(known_project.uid))

        # Assert
        assert exit_code == ExitCode.OK
        assert "locked  skipped" in out
        assert "those skipped are left as they are" in out

    def test_waits_only_for_the_batches_queued(
        self,
        decoy: Decoy,
        remap_service: RemapService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        searched = named_batch(
            known_project, "searched", BatchStatus.METADATA_SEARCH_COMPLETE
        )
        locked = named_batch(known_project, "locked", BatchStatus.LOCKED)
        decoy.when(remap_service.remap_project(known_project.uid)).then_return(
            ProjectRemap(queued=[searched], skipped=[locked])
        )
        decoy.when(remap_service.remapping_is_queued(searched.uid)).then_return(
            True, False
        )
        decoy.when(remap_service.remapping_failed(searched.uid)).then_return(False)

        # Act
        exit_code, _, err = run(
            capsys, "project", "remap", str(known_project.uid), "--wait"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert err == "Waiting for the remap of project project name...\n"
        decoy.verify(remap_service.remapping_is_queued(locked.uid), times=0)


class TestMigration:
    def test_start_waits_until_planned(
        self,
        decoy: Decoy,
        schema_migration_service: SchemaMigrationService,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(schema_migration_service.start(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.PLANNING)
        )
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.PLANNING),
            migration_of(known_project, MigrationStatus.CURATING),
        )

        # Act
        exit_code, out, err = run(
            capsys,
            "project",
            "migration",
            "start",
            str(known_project.uid),
            "--wait",
            "--json",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["status"] == MigrationStatus.CURATING.value
        assert err == "Waiting for planning the migration of project project name...\n"
        assert opened_with_queue == [True]

    def test_start_is_refused_as_the_web_app_refuses_it(
        self,
        decoy: Decoy,
        schema_migration_service: SchemaMigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(schema_migration_service.start(known_project.uid)).then_raise(
            NotAllowedActionError("The project has a stored batch.")
        )

        # Act
        exit_code, _, err = run(
            capsys, "project", "migration", "start", str(known_project.uid)
        )

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert err == "Refused: The project has a stored batch.\n"

    def test_planning_that_failed_fails_the_command(
        self,
        decoy: Decoy,
        schema_migration_service: SchemaMigrationService,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(schema_migration_service.start(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.PLANNING)
        )
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.FAILED)
        )

        # Act
        exit_code, out, err = run(
            capsys,
            "project",
            "migration",
            "start",
            str(known_project.uid),
            "--wait",
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert "planning broke" in out
        assert "revert it with slidetap project migration revert" in err

    def test_show_lists_the_attribute_issues(
        self,
        decoy: Decoy,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        issue = AttributeMigrationIssue(uid=uuid4(), problem="Clark level dropped")
        entity = EntityMigrationIssues(
            uid=uuid4(),
            identifier="case 1",
            target_schema_uid=uuid4(),
            attribute_issues=[issue],
        )
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.CURATING, [entity])
        )

        # Act
        exit_code, out, _ = run(
            capsys, "project", "migration", "show", str(known_project.uid)
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert "open issues  1" in out
        assert f"{issue.uid}  case 1  Clark level dropped  no" in out
        assert opened_with_queue == [False]

    def test_show_of_a_failed_migration_shows_why(
        self,
        decoy: Decoy,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        """Looking at a migration that failed is no failure of the command."""
        # Arrange
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.FAILED)
        )

        # Act
        exit_code, out, _ = run(
            capsys, "project", "migration", "show", str(known_project.uid)
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert "status       failed" in out
        assert "error        planning broke" in out

    def test_show_of_a_project_without_a_migration_is_an_error(
        self,
        decoy: Decoy,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(migration_service.get(known_project.uid)).then_raise(
            NotFoundError("No migration.")
        )

        # Act
        exit_code, _, err = run(
            capsys, "project", "migration", "show", str(known_project.uid)
        )

        # Assert
        assert exit_code == ExitCode.FAILED
        assert err == f"Error: Project {known_project.uid} has no migration.\n"

    def test_resolve_needs_empty_and_never_opens_the_container(
        self,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Act
        exit_code, _, err = run(
            capsys,
            "project",
            "migration",
            "resolve",
            str(known_project.uid),
            str(uuid4()),
        )

        # Assert
        assert exit_code == ExitCode.USAGE
        assert "resolved with a value in the web app" in err
        assert opened_with_queue == []

    def test_resolve_leaves_the_attribute_empty(
        self,
        decoy: Decoy,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        issue = AttributeMigrationIssue(
            uid=uuid4(), problem="dropped", resolved_at=datetime.datetime(2026, 1, 2)
        )
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.CURATING)
        )
        decoy.when(
            migration_service.resolve(known_project.uid, issue.uid, None)
        ).then_return(issue)

        # Act
        exit_code, out, _ = run(
            capsys,
            "project",
            "migration",
            "resolve",
            str(known_project.uid),
            str(issue.uid),
            "--empty",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert out == f"Attribute issue {issue.uid} resolved, left empty.\n"

    def test_submit_waits_until_completed_and_prints_the_project(
        self,
        decoy: Decoy,
        schema_migration_service: SchemaMigrationService,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        completing = migration_of(known_project, MigrationStatus.COMPLETING)
        # Curated when submitted, then completing twice, then gone as completed.
        answers = iter(
            [
                migration_of(known_project, MigrationStatus.CURATING),
                completing,
                completing,
                None,
            ]
        )

        def get(_: UUID) -> ProjectMigration:
            answer = next(answers)
            if answer is None:
                raise NotFoundError("No migration.")
            return answer

        decoy.when(migration_service.get(known_project.uid)).then_do(get)
        decoy.when(schema_migration_service.submit(known_project.uid)).then_return(
            completing
        )

        # Act
        exit_code, out, err = run(
            capsys,
            "project",
            "migration",
            "submit",
            str(known_project.uid),
            "--wait",
            "--json",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert err == (
            "Waiting for completing the migration of project project name...\n"
        )
        assert next(answers, "asked no more") == "asked no more"
        assert json.loads(out)["uid"] == str(known_project.uid)
        assert opened_with_queue == [True]

    def test_revert_prints_the_project(
        self,
        decoy: Decoy,
        migration_service: MigrationService,
        known_project: Project,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(migration_service.get(known_project.uid)).then_return(
            migration_of(known_project, MigrationStatus.FAILED)
        )
        decoy.when(migration_service.revert(known_project.uid)).then_return(
            known_project
        )

        # Act
        exit_code, out, _ = run(
            capsys,
            "project",
            "migration",
            "revert",
            str(known_project.uid),
            "--json",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert json.loads(out)["uid"] == str(known_project.uid)
        assert opened_with_queue == [False]


class TestMappersStale:
    def test_lists_the_stale_mapping_items_and_removes_nothing(
        self,
        decoy: Decoy,
        mapper_service: MapperService,
        opened_with_queue: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        mapper = Mapper(
            uid=uuid4(),
            name="Clark level",
            attribute_schema_uid=uuid4(),
            root_attribute_schema_uid=uuid4(),
        )
        mapping = MappingItem(
            uid=uuid4(),
            mapper_uid=mapper.uid,
            expression="II.{0,1}",
            attribute=StringAttribute(
                uid=uuid4(), schema_uid=uuid4(), display_value="II"
            ),
            hits=12,
        )
        decoy.when(mapper_service.get_stale_mapping_items()).then_return(
            [(mapper, mapping)]
        )

        # Act
        exit_code, out, _ = run(capsys, "mappers", "stale")

        # Assert
        assert exit_code == ExitCode.OK
        assert f"Clark level  II.{{0,1}}    II       12    {mapping.uid}" in out
        assert out.rstrip().endswith("as nothing stored tells it apart.")
        assert opened_with_queue == [False]
