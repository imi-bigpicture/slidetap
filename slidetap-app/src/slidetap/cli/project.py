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
create, complete, export, delete, remap and migrate as the web app does.

A migration, under ``slidetap project migration``, is planned in the
background, its attribute issues resolved, and then submitted, which completes
it in the background; or reverted at any point before it is completed.

Those that change a project need the task queue, which the application's
``cli_container`` gives.
"""

from typing import Annotated
from uuid import UUID

import typer
from dishka import FromDishka

from slidetap.cli.batch import (
    BATCH_HEADERS,
    batch_rows,
    describe_failed_images,
    failed_images,
    finish_remap,
)
from slidetap.cli.change import Yes, confirm
from slidetap.cli.context import inject
from slidetap.cli.errors import CliError, ExitCode
from slidetap.cli.output import (
    Json,
    print_heading,
    print_json,
    print_record,
    print_table,
)
from slidetap.cli.wait import TimeoutOption, Waiter, WaitOption, waiter
from slidetap.migrations.cli import DbUri
from slidetap.model import (
    BatchStatus,
    MigrationStatus,
    NotFoundError,
    Project,
    ProjectMigration,
    ProjectStatus,
)
from slidetap.model.batch_status import BUSY_BATCH_STATUSES
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
    RemapService,
    SchemaMigrationService,
)
from slidetap.services import (
    BatchService,
    MigrationService,
    ProjectService,
)

app = typer.Typer(
    help=(
        "Look at the projects, create, complete, export, delete, remap and "
        "migrate them."
    ),
    no_args_is_help=True,
)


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
            batch.status in BUSY_BATCH_STATUSES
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
        for name, count in failed_images(batch_service, batch).items():
            failed[name] = failed.get(name, 0) + count
    if failed:
        raise CliError(f"Project {latest.name}: {describe_failed_images(failed)}.")


@app.command("list")
@inject
def list_command(
    project_service: FromDishka[ProjectService], db_uri: DbUri = "", json: Json = False
) -> None:
    """List every project, oldest first."""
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


@app.command("show")
@inject
def show_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    batch_service: FromDishka[BatchService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Show a project and its batches."""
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


@app.command("create")
@inject
def create_command(
    name: Annotated[str, typer.Argument(help="The name of the project.")],
    metadata_import_service: FromDishka[MetadataImportService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Create a project, with its dataset and a default batch."""
    print_project(metadata_import_service.create_project(name), json)


@app.command("complete")
@inject
def complete_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    batch_service: FromDishka[BatchService],
    image_pipeline_service: FromDishka[ImagePipelineService],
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
    require_project(project_service, uid)
    project = image_pipeline_service.complete_project(uid)
    finish_project(project_service, batch_service, project, waiting, json)


@app.command("export")
@inject
def export_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    batch_service: FromDishka[BatchService],
    metadata_export_service: FromDishka[MetadataExportService],
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Export the metadata of a project whose images are all in the outbox."""
    waiting = waiter(wait, timeout)
    require_project(project_service, uid)
    project = metadata_export_service.export_project(uid)
    finish_project(project_service, batch_service, project, waiting, json)


@app.command("delete")
@inject
def delete_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    batch_service: FromDishka[BatchService],
    deletion_service: FromDishka[DeletionService],
    yes: Yes = False,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Delete a project, its batches and its items. Needs --yes."""
    waiting = waiter(wait, timeout)
    project = require_project(project_service, uid)
    confirm(
        yes, f"Deleting project {project.name} removes it, its batches and its items."
    )
    deleting = deletion_service.delete_project(uid)
    finish_project(project_service, batch_service, deleting, waiting, json)


@app.command("remap")
@inject
def remap_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    remap_service: FromDishka[RemapService],
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Apply the mappers of a project again to each batch that can be remapped.

    Each batch is remapped as Remap on a batch in the web app does: only one
    that is searched, pre-processed or processed, in a project that can be
    changed. The others, such as those curated or stored, are listed as skipped
    and left as they are, rather than stopping the rest. With --wait, a remap
    that fails makes the command fail.
    """
    waiting = waiter(wait, timeout)
    project = require_project(project_service, uid)
    remap = remap_service.remap_project(uid)
    if json:
        print_json({"queued": remap.queued, "skipped": remap.skipped})
    else:
        print_table(
            ("uid", "name", "status", "remap"),
            [
                *(
                    (batch.uid, batch.name, batch.status, "queued")
                    for batch in remap.queued
                ),
                *(
                    (batch.uid, batch.name, batch.status, "skipped")
                    for batch in remap.skipped
                ),
            ],
        )
        if remap.skipped:
            typer.echo(
                "A batch is only remapped while searched, pre-processed or "
                "processed; those skipped are left as they are."
            )
    finish_remap(
        remap_service, remap.queued, waiting, f"the remap of project {project.name}"
    )


migration_app = typer.Typer(
    help="Migrate a project to the root schema of new projects.",
    no_args_is_help=True,
)
app.add_typer(migration_app, name="migration")


def current_migration(
    migration_service: MigrationService, project_uid: UUID
) -> ProjectMigration | None:
    """The migration of a project, or None if it has none."""
    try:
        return migration_service.get(project_uid)
    except NotFoundError:
        return None


def require_migration(
    migration_service: MigrationService, project_uid: UUID
) -> ProjectMigration:
    """The migration of a project.

    Raises
    ------
    CliError
        If the project has no migration.
    """
    migration = current_migration(migration_service, project_uid)
    if migration is None:
        raise CliError(f"Project {project_uid} has no migration.")
    return migration


def open_issue_count(migration: ProjectMigration) -> int:
    """How many attribute issues of a migration are not resolved."""
    return sum(
        1
        for entity in migration.issues
        for issue in entity.attribute_issues
        if issue.resolved_at is None
    )


def migration_fields(migration: ProjectMigration) -> list[tuple[str, object]]:
    """The fields of a migration worth reading at a glance."""
    progress = migration.progress
    return [
        ("project", migration.project_uid),
        ("status", migration.status),
        ("error", migration.error),
        (
            "progress",
            f"{progress.step.value} {progress.done}/{progress.total}"
            if progress is not None
            else None,
        ),
        ("from root", migration.source_root_schema_uid),
        ("to root", migration.target_root_schema_uid),
        ("open issues", open_issue_count(migration)),
        ("created", migration.created),
        ("updated", migration.updated),
    ]


def print_migration(migration: ProjectMigration, json: bool) -> None:
    """Print a migration and its attribute issues."""
    if json:
        print_json(migration)
    else:
        print_record(migration_fields(migration))
        print_heading("Attribute issues")
        print_table(
            ("uid", "entity", "problem", "resolved"),
            [
                (
                    issue.uid,
                    entity.identifier,
                    issue.problem,
                    issue.resolved_at is not None,
                )
                for entity in migration.issues
                for issue in entity.attribute_issues
            ],
        )


def finish_migration(migration: ProjectMigration, json: bool) -> None:
    """Print a migration waited for.

    Raises
    ------
    CliError
        If the migration failed.
    """
    print_migration(migration, json)
    if migration.status == MigrationStatus.FAILED:
        raise CliError(
            f"The migration of project {migration.project_uid} failed, revert it "
            "with slidetap project migration revert."
        )


def wait_for_migration(
    migration_service: MigrationService,
    project_uid: UUID,
    status: MigrationStatus,
    waiting: Waiter,
    what: str,
) -> ProjectMigration | None:
    """Wait until the migration of a project leaves a status, and return it as
    it is then, or None if it is gone, as a completed migration is."""
    # Read by the first ask of the wait, which is made at once.
    latest: ProjectMigration | None = None

    def is_running() -> bool:
        nonlocal latest
        latest = current_migration(migration_service, project_uid)
        return latest is not None and latest.status == status

    waiting.wait(is_running, what)
    return latest


IssueArgument = Annotated[
    UUID, typer.Argument(help="The attribute issue, as show lists it.")
]
EmptyOption = Annotated[
    bool,
    typer.Option(
        "--empty",
        help="Leave the attribute empty, or accept it as dropped.",
    ),
]


@migration_app.command("start")
@inject
def migration_start_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    migration_service: FromDishka[MigrationService],
    schema_migration_service: FromDishka[SchemaMigrationService],
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Start migrating a project to the root schema of new projects.

    The migration is planned in the background, and nothing of the project can
    be changed until it is submitted and completed, or reverted. Refused where
    the web app refuses it, such as for a project with a curated or stored
    batch. With --wait, waits until it is planned.
    """
    waiting = waiter(wait, timeout)
    project = require_project(project_service, uid)
    migration = schema_migration_service.start(uid)
    if waiting is None:
        print_migration(migration, json)
        return
    planned = wait_for_migration(
        migration_service,
        uid,
        MigrationStatus.PLANNING,
        waiting,
        f"planning the migration of project {project.name}",
    )
    if planned is None:
        raise CliError(f"The migration of project {project.name} was reverted.")
    finish_migration(planned, json)


@migration_app.command("show")
@inject
def migration_show_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    migration_service: FromDishka[MigrationService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Show the migration of a project and its attribute issues."""
    require_project(project_service, uid)
    print_migration(require_migration(migration_service, uid), json)


@migration_app.command("resolve")
@inject
def migration_resolve_command(
    uid: UUID,
    issue: IssueArgument,
    project_service: FromDishka[ProjectService],
    migration_service: FromDishka[MigrationService],
    empty: EmptyOption = False,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Resolve an attribute issue of a migration by leaving it empty.

    Takes --empty, which leaves the attribute empty or accepts it as dropped. An
    issue is resolved with a value in the web app.
    """
    if not empty:
        raise CliError(
            "Give --empty: an issue is resolved with a value in the web app.",
            ExitCode.USAGE,
        )
    require_project(project_service, uid)
    require_migration(migration_service, uid)
    resolved = migration_service.resolve(uid, issue, None)
    if json:
        print_json(resolved)
    else:
        typer.echo(f"Attribute issue {resolved.uid} resolved, left empty.")


@migration_app.command("submit")
@inject
def migration_submit_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    migration_service: FromDishka[MigrationService],
    schema_migration_service: FromDishka[SchemaMigrationService],
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Complete a migration whose attribute issues are all resolved.

    The migration is completed in the background. With --wait, waits until it
    is, and prints the migrated project.
    """
    waiting = waiter(wait, timeout)
    project = require_project(project_service, uid)
    require_migration(migration_service, uid)
    migration = schema_migration_service.submit(uid)
    if waiting is None:
        print_migration(migration, json)
        return
    completed = wait_for_migration(
        migration_service,
        uid,
        MigrationStatus.COMPLETING,
        waiting,
        f"completing the migration of project {project.name}",
    )
    if completed is not None:
        finish_migration(completed, json)
        return
    print_project(require_project(project_service, uid), json)


@migration_app.command("revert")
@inject
def migration_revert_command(
    uid: UUID,
    project_service: FromDishka[ProjectService],
    migration_service: FromDishka[MigrationService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Revert the migration of a project, leaving the project as it was.

    Also for a migration that failed. Nothing of the project is changed until a
    migration is completed.
    """
    require_project(project_service, uid)
    require_migration(migration_service, uid)
    print_project(migration_service.revert(uid), json)
