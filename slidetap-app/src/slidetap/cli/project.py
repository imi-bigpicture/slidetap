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

"""``slidetap project``: the projects of an application, for looking at."""

from uuid import UUID

import typer

from slidetap.cli.batch import BATCH_HEADERS, batch_rows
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
from slidetap.services import BatchService, ProjectService

app = typer.Typer(help="Look at the projects.", no_args_is_help=True)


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
    project = project_service.get_optional(uid)
    if project is None:
        raise CliError(f"No project {uid}.")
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
