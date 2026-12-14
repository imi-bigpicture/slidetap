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

"""``slidetap project``: the projects of an application, to look at and to
create, complete, export and delete as the web app does.

Those that change a project open the task queue, so the application's
``create_container()`` must take further providers.
"""

from typing import Annotated
from uuid import UUID

import typer
from dishka import Container

from slidetap.cli.batch import (
    BATCH_HEADERS,
    WAITED_BATCH_STATUSES,
    batch_rows,
    describe_failed_images,
    failed_images,
)
from slidetap.cli.change import Yes, confirm
from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import CliError
from slidetap.cli.output import (
    Json,
    print_heading,
    print_json,
    print_record,
    print_table,
)
from slidetap.cli.wait import TimeoutOption, Waiter, WaitOption, waiter
from slidetap.migrations.cli import DbUri
from slidetap.model import BatchStatus, Project, ProjectStatus
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
)
from slidetap.services import BatchService, ItemService, ProjectService, SchemaService

app = typer.Typer(
    help="Look at the projects, create, complete, export and delete them.",
    no_args_is_help=True,
)


def list_projects(project_service: ProjectService, json: bool) -> None:
    """Print every project."""
    projects = sorted(project_service.get_all(), key=lambda project: project.created)
    if json:
        print_json(projects)
        return
    print_table(
        ("uid", "name", "status", "created"),
        [
            (project.uid, project.name, project.status, project.created)
            for project in projects
        ],
    )


def show_project(
    project_service: ProjectService,
    batch_service: BatchService,
    uid: UUID,
    json: bool,
) -> None:
    """Print a project and its batches.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    project = require_project(project_service, uid)
    batches = sorted(
        batch_service.get_all(project_uid=uid), key=lambda batch: batch.created
    )
    if json:
        print_json({"project": project, "batches": batches})
        return
    print_record(project_fields(project))
    print_heading("Batches")
    print_table(BATCH_HEADERS, batch_rows(batches))


def project_fields(project: Project) -> list[tuple[str, object]]:
    """The fields of a project worth reading at a glance."""
    return [
        ("uid", project.uid),
        ("name", project.name),
        ("status", project.status),
        ("status message", project.status_message),
        ("status updated", project.status_updated),
        ("created", project.created),
        ("exported", project.exported),
        ("root schema", project.root_schema_uid),
        ("dataset", project.dataset_uid),
        ("storage folder", project.storage_folder),
    ]


def require_project(project_service: ProjectService, uid: UUID) -> Project:
    """The project with the uid.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    project = project_service.get_optional(uid)
    if project is None:
        raise CliError(f"No project {uid}.")
    return project


def print_project(project: Project, json: bool) -> None:
    """Print a project as a step left it.

    Raises
    ------
    CliError
        If the step left the project failed.
    """
    if json:
        print_json(project)
    else:
        print_record(project_fields(project))
    if project.status == ProjectStatus.FAILED:
        raise CliError(f"Project {project.name} failed, see its status message.")


WAITED_PROJECT_STATUSES = frozenset({ProjectStatus.EXPORTING, ProjectStatus.DELETING})
"""The statuses of a project that ``--wait`` waits for it to leave, besides
those of its batches."""


def finish_project(
    project_service: ProjectService,
    batch_service: BatchService,
    item_service: ItemService,
    schema_service: SchemaService,
    project: Project,
    waiting: Waiter | None,
    json: bool,
) -> None:
    """Print a project a step queued work for, once the work is done if waited
    for: until neither the project nor any of its batches is running.

    A project deleted while waited for is said to be, or printed as ``null``
    with ``json``.

    Raises
    ------
    CliError
        If the project, a batch of it or an image of it failed, or the wait
        timed out or was stopped.
    """
    if waiting is None:
        print_project(project, json)
        return
    latest: Project | None = project

    def is_running() -> bool:
        nonlocal latest
        latest = project_service.get_optional(project.uid)
        if latest is None:
            return False
        return latest.status in WAITED_PROJECT_STATUSES or any(
            batch.status in WAITED_BATCH_STATUSES
            for batch in batch_service.get_all(project_uid=project.uid)
        )

    waiting.wait(is_running, f"project {project.name}")
    if latest is None:
        if json:
            print_json(None)
        else:
            typer.echo(f"Project {project.name} is deleted.")
        return
    print_project(latest, json)
    batches = list(batch_service.get_all(project_uid=project.uid))
    failed_batches = [
        batch.name for batch in batches if batch.status == BatchStatus.FAILED
    ]
    if failed_batches:
        raise CliError(
            f"Project {latest.name}: batches failed: {', '.join(failed_batches)}."
        )
    failed: dict[str, int] = {}
    for batch in batches:
        for name, count in failed_images(
            project_service, item_service, schema_service, batch
        ).items():
            failed[name] = failed.get(name, 0) + count
    if failed:
        raise CliError(f"Project {latest.name}: {describe_failed_images(failed)}.")


def create_project(
    metadata_import_service: MetadataImportService, name: str, json: bool
) -> None:
    """Create a project, with its dataset and default batch, and print it."""
    print_project(metadata_import_service.create_project(name), json)


def complete_project(
    project_service: ProjectService,
    image_pipeline_service: ImagePipelineService,
    uid: UUID,
) -> Project:
    """Queue storing the images of every curated batch of a project to the
    outbox.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    require_project(project_service, uid)
    return image_pipeline_service.complete_project(uid)


def export_project(
    project_service: ProjectService,
    metadata_export_service: MetadataExportService,
    uid: UUID,
) -> Project:
    """Queue the export of the metadata of a project whose images are all in
    the outbox.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    require_project(project_service, uid)
    return metadata_export_service.export_project(uid)


def delete_project(
    project_service: ProjectService,
    deletion_service: DeletionService,
    uid: UUID,
    yes: bool,
) -> Project:
    """Mark a project as deleting and queue its deletion.

    Raises
    ------
    CliError
        If there is no project with the uid, or ``yes`` is not given.
    """
    project = require_project(project_service, uid)
    confirm(
        yes, f"Deleting project {project.name} removes it, its batches and its items."
    )
    return deletion_service.delete_project(uid)


def _finish(
    container: Container, project: Project, waiting: Waiter | None, json: bool
) -> None:
    """Print a project a command queued work for, as :func:`finish_project`
    does."""
    finish_project(
        container.get(ProjectService),
        container.get(BatchService),
        container.get(ItemService),
        container.get(SchemaService),
        project,
        waiting,
        json,
    )


@app.command("list")
def list_command(db_uri: DbUri = "", json: Json = False) -> None:
    """List every project, oldest first."""
    with ApplicationContainer.open(db_uri) as container:
        list_projects(container.get(ProjectService), json)


@app.command("show")
def show_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Show a project and its batches."""
    with ApplicationContainer.open(db_uri) as container:
        show_project(
            container.get(ProjectService), container.get(BatchService), uid, json
        )


@app.command("create")
def create_command(
    name: Annotated[str, typer.Argument(help="The name of the project.")],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Create a project, with its dataset and a default batch."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        create_project(container.get(MetadataImportService), name, json)


@app.command("complete")
def complete_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Store the images of every batch of a project to the outbox.

    Every batch of the project must be curated first. With --wait, a batch or an
    image that fails makes the command fail.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        project = complete_project(
            container.get(ProjectService), container.get(ImagePipelineService), uid
        )
        _finish(container, project, waiting, json)


@app.command("export")
def export_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Export the metadata of a project whose images are all in the outbox."""
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        project = export_project(
            container.get(ProjectService), container.get(MetadataExportService), uid
        )
        _finish(container, project, waiting, json)


@app.command("delete")
def delete_command(
    uid: UUID,
    yes: Yes = False,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Delete a project, its batches and its items. Needs --yes."""
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        project = delete_project(
            container.get(ProjectService), container.get(DeletionService), uid, yes
        )
        _finish(container, project, waiting, json)
