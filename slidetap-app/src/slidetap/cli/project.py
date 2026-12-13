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

from slidetap.cli.batch import BATCH_HEADERS, batch_rows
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
from slidetap.migrations.cli import DbUri
from slidetap.model import Project
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
)
from slidetap.services import BatchService, ProjectService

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
    """Print a project as a step left it."""
    if json:
        print_json(project)
        return
    print_record(project_fields(project))


def create_project(
    metadata_import_service: MetadataImportService, name: str, json: bool
) -> None:
    """Create a project, with its dataset and default batch, and print it."""
    print_project(metadata_import_service.create_project(name), json)


def complete_project(
    project_service: ProjectService,
    image_pipeline_service: ImagePipelineService,
    uid: UUID,
    json: bool,
) -> None:
    """Queue storing the images of every curated batch of a project to the
    outbox, and print the project.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    require_project(project_service, uid)
    print_project(image_pipeline_service.complete_project(uid), json)


def export_project(
    project_service: ProjectService,
    metadata_export_service: MetadataExportService,
    uid: UUID,
    json: bool,
) -> None:
    """Queue the export of the metadata of a project whose images are all in
    the outbox, and print it.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    require_project(project_service, uid)
    print_project(metadata_export_service.export_project(uid), json)


def delete_project(
    project_service: ProjectService,
    deletion_service: DeletionService,
    uid: UUID,
    yes: bool,
    json: bool,
) -> None:
    """Mark a project as deleting, queue its deletion, and print it.

    Raises
    ------
    CliError
        If there is no project with the uid, or ``yes`` is not given.
    """
    project = require_project(project_service, uid)
    confirm(
        yes, f"Deleting project {project.name} removes it, its batches and its items."
    )
    print_project(deletion_service.delete_project(uid), json)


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
def complete_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Store the images of every batch of a project to the outbox.

    Every batch of the project must be curated first.
    """
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        complete_project(
            container.get(ProjectService),
            container.get(ImagePipelineService),
            uid,
            json,
        )


@app.command("export")
def export_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Export the metadata of a project whose images are all in the outbox."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        export_project(
            container.get(ProjectService),
            container.get(MetadataExportService),
            uid,
            json,
        )


@app.command("delete")
def delete_command(
    uid: UUID, yes: Yes = False, db_uri: DbUri = "", json: Json = False
) -> None:
    """Delete a project, its batches and its items. Needs --yes."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        delete_project(
            container.get(ProjectService),
            container.get(DeletionService),
            uid,
            yes,
            json,
        )
