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

"""``slidetap batch``: the batches of the projects, to look at and to take
through their steps as the web app does.

A step that runs in the background, such as searching or processing, is queued
and the command returns at once with the batch in its new status. Those
commands open the task queue, so the application's ``create_container()`` must
take further providers.
"""

import mimetypes
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer
from dishka import Container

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
from slidetap.model import (
    Batch,
    BatchCreate,
    BatchStatus,
    File,
    ImageSchema,
    ImageStatus,
)
from slidetap.model.base_model import CamelCaseBaseModel
from slidetap.model.batch_status import RUNNING_BATCH_STATUSES
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
    RemapService,
)
from slidetap.services import BatchService, ItemService, ProjectService, SchemaService

app = typer.Typer(
    help="Look at the batches and take them through their steps.",
    no_args_is_help=True,
)

BATCH_HEADERS = ("uid", "name", "status", "default", "created")


class BatchStatusName(StrEnum):
    """The batch statuses by name, as an option takes them: the values of
    :class:`BatchStatus` are numbers, which say nothing on the command line.

    Has a member for every batch status, by the same name.
    """

    INITIALIZED = "initialized"
    METADATA_SEARCHING = "metadata_searching"
    METADATA_SEARCH_COMPLETE = "metadata_search_complete"
    IMAGE_PRE_PROCESSING = "image_pre_processing"
    IMAGE_PRE_PROCESSING_COMPLETE = "image_pre_processing_complete"
    IMAGE_POST_PROCESSING = "image_post_processing"
    IMAGE_POST_PROCESSING_COMPLETE = "image_post_processing_complete"
    LOCKED = "locked"
    IMAGE_STORING = "image_storing"
    COMPLETED = "completed"
    FAILED = "failed"
    DELETING = "deleting"
    DELETED = "deleted"
    EXPORTING = "exporting"
    EXPORTED = "exported"

    @property
    def status(self) -> BatchStatus:
        """The batch status of the name."""
        return BatchStatus[self.name]


def batch_rows(batches: list[Batch]) -> list[tuple[object, ...]]:
    """The batches as rows under :data:`BATCH_HEADERS`."""
    return [
        (batch.uid, batch.name, batch.status, batch.is_default, batch.created)
        for batch in batches
    ]


class ItemCount(CamelCaseBaseModel):
    """How many items of one item schema a batch holds."""

    schema_name: str
    total: int
    selected: int
    images_by_status: dict[str, int] | None = None
    """For an image schema, how many images are in each status that any is in."""


def list_batches(
    batch_service: BatchService,
    project_uid: UUID | None,
    status: BatchStatus | None,
    json: bool,
) -> None:
    """Print the batches, oldest first, of a project and in a status if given."""
    batches = sorted(
        batch_service.get_all(project_uid=project_uid, status=status),
        key=lambda batch: batch.created,
    )
    if json:
        print_json(batches)
        return
    print_table(BATCH_HEADERS, batch_rows(batches))


def show_batch(
    batch_service: BatchService,
    project_service: ProjectService,
    item_service: ItemService,
    schema_service: SchemaService,
    uid: UUID,
    json: bool,
) -> None:
    """Print a batch and how many items of each schema it holds.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    batch = require_batch(batch_service, uid)
    dataset_uid = project_service.get(batch.project_uid).dataset_uid
    counts = count_items(item_service, schema_service, dataset_uid, batch.uid)
    if json:
        print_json({"batch": batch, "items": counts})
        return
    print_record(batch_fields(batch))
    print_heading("Items")
    print_table(
        ("schema", "total", "selected", "images by status"),
        [
            (
                count.schema_name,
                count.total,
                count.selected,
                ", ".join(
                    f"{name} {number}"
                    for name, number in (count.images_by_status or {}).items()
                )
                or None,
            )
            for count in counts
        ],
    )


def count_items(
    item_service: ItemService,
    schema_service: SchemaService,
    dataset_uid: UUID,
    batch_uid: UUID,
) -> list[ItemCount]:
    """How many items of each item schema a batch holds, in the order the
    schema shows them."""
    root = schema_service.root_of_dataset(dataset_uid)
    schemas = sorted(root.items.values(), key=lambda schema: schema.display_order)
    return [
        ItemCount(
            schema_name=schema.display_name,
            total=item_service.get_count_for_schema(schema.uid, dataset_uid, batch_uid),
            selected=item_service.get_count_for_schema(
                schema.uid, dataset_uid, batch_uid, selected=True
            ),
            images_by_status=(
                count_images(item_service, schema, dataset_uid, batch_uid)
                if isinstance(schema, ImageSchema)
                else None
            ),
        )
        for schema in schemas
    ]


def count_images(
    item_service: ItemService,
    schema: ImageSchema,
    dataset_uid: UUID,
    batch_uid: UUID,
) -> dict[str, int]:
    """How many images of the schema are in each status any is in."""
    counts = {
        image_status.name.lower(): item_service.get_count_for_schema(
            schema.uid, dataset_uid, batch_uid, status_filter=[image_status]
        )
        for image_status in ImageStatus
    }
    return {name: count for name, count in counts.items() if count > 0}


def require_batch(batch_service: BatchService, uid: UUID) -> Batch:
    """The batch with the uid.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    batch = batch_service.get_optional(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    return batch


def batch_fields(batch: Batch) -> list[tuple[str, object]]:
    """The fields of a batch worth reading at a glance."""
    return [
        ("uid", batch.uid),
        ("name", batch.name),
        ("project", batch.project_uid),
        ("status", batch.status),
        ("status message", batch.status_message),
        ("status updated", batch.status_updated),
        ("default", batch.is_default),
        ("created", batch.created),
        ("storage folder", batch.storage_folder),
    ]


def print_batch(batch: Batch, json: bool) -> None:
    """Print a batch as a step left it.

    Raises
    ------
    CliError
        If the step left the batch failed, as a search that could not be queued
        does.
    """
    if json:
        print_json(batch)
    else:
        print_record(batch_fields(batch))
    if batch.status == BatchStatus.FAILED:
        raise CliError(f"Batch {batch.name} failed, see its status message.")


WAITED_BATCH_STATUSES = RUNNING_BATCH_STATUSES | {
    BatchStatus.EXPORTING,
    BatchStatus.DELETING,
}
"""The statuses of a batch that ``--wait`` waits for it to leave."""

FAILED_IMAGE_STATUSES = (
    ImageStatus.DOWNLOADING_FAILED,
    ImageStatus.PRE_PROCESSING_FAILED,
    ImageStatus.POST_PROCESSING_FAILED,
    ImageStatus.STORING_FAILED,
)


def failed_images(
    project_service: ProjectService,
    item_service: ItemService,
    schema_service: SchemaService,
    batch: Batch,
) -> dict[str, int]:
    """How many images of a batch are in each failed status any is in."""
    dataset_uid = project_service.get(batch.project_uid).dataset_uid
    image_schemas = schema_service.root_of_dataset(dataset_uid).images.values()
    counts = {
        image_status.name.lower(): sum(
            item_service.get_count_for_schema(
                image_schema.uid, dataset_uid, batch.uid, status_filter=[image_status]
            )
            for image_schema in image_schemas
        )
        for image_status in FAILED_IMAGE_STATUSES
    }
    return {name: count for name, count in counts.items() if count > 0}


def describe_failed_images(failed: dict[str, int]) -> str:
    """Failed images by status, such as "3 images failed: downloading_failed 3"."""
    return f"{sum(failed.values())} images failed: " + ", ".join(
        f"{name} {count}" for name, count in failed.items()
    )


def finish_batch(
    batch_service: BatchService,
    project_service: ProjectService,
    item_service: ItemService,
    schema_service: SchemaService,
    batch: Batch,
    waiter: Waiter | None,
    json: bool,
) -> None:
    """Print a batch a step queued work for, once the work is done if waited
    for.

    A batch deleted while waited for is said to be, or printed as ``null``
    with ``json``.

    Raises
    ------
    CliError
        If the batch failed, an image of it failed, or the wait timed out or was
        stopped.
    """
    if waiter is None:
        print_batch(batch, json)
        return
    latest: Batch | None = batch

    def is_running() -> bool:
        nonlocal latest
        latest = batch_service.get_optional(batch.uid)
        return latest is not None and latest.status in WAITED_BATCH_STATUSES

    waiter.wait(is_running, f"batch {batch.name}")
    if latest is None:
        if json:
            print_json(None)
        else:
            typer.echo(f"Batch {batch.name} is deleted.")
        return
    print_batch(latest, json)
    failed = failed_images(project_service, item_service, schema_service, latest)
    if failed:
        raise CliError(f"Batch {latest.name}: {describe_failed_images(failed)}.")


CONTENT_TYPES = {
    ".json": "application/json",
    ".csv": "text/csv",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
"""The content types of the files the importers read, by extension.

Given here rather than guessed: on Windows :mod:`mimetypes` reads the registry,
which may call a CSV file ``application/vnd.ms-excel``.
"""


def content_type_of(path: Path) -> str:
    """The content type of a file, by its extension."""
    content_type = CONTENT_TYPES.get(path.suffix.lower())
    if content_type is not None:
        return content_type
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def create_batch(
    batch_service: BatchService,
    project_service: ProjectService,
    project_uid: UUID,
    name: str,
    json: bool,
) -> None:
    """Create a batch in a project and print it.

    Raises
    ------
    CliError
        If there is no project with the uid.
    """
    if project_service.get_optional(project_uid) is None:
        raise CliError(f"No project {project_uid}.")
    print_batch(
        batch_service.create(BatchCreate(name=name, project_uid=project_uid)), json
    )


def search_batch(
    batch_service: BatchService,
    metadata_import_service: MetadataImportService,
    uid: UUID,
    path: Path,
    content_type: str | None,
    yes: bool,
) -> Batch:
    """Queue the metadata search of a batch with the criteria in a file.

    Searching a batch that has been searched clears out what it holds first, so
    that needs ``yes``.

    Raises
    ------
    CliError
        If there is no batch with the uid, or it has been searched and ``yes``
        is not given.
    """
    batch = require_batch(batch_service, uid)
    if batch.status != BatchStatus.INITIALIZED:
        confirm(yes, f"Searching batch {batch.name} again clears out what it holds.")
    with path.open("rb") as stream:
        searched = metadata_import_service.search(
            uid, File(path.name, content_type or content_type_of(path), stream)
        )
    return searched


def pre_process_batch(
    batch_service: BatchService,
    image_pipeline_service: ImagePipelineService,
    uid: UUID,
) -> Batch:
    """Queue the pre-processing of the images of a batch, removing what is not
    selected.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    batch = image_pipeline_service.pre_process_batch(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    return batch


def process_batch(
    batch_service: BatchService,
    image_pipeline_service: ImagePipelineService,
    uid: UUID,
) -> Batch:
    """Queue the post-processing of the images of a batch, removing what is not
    selected.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    batch = image_pipeline_service.export(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    return batch


def lock_batch(batch_service: BatchService, uid: UUID, json: bool) -> None:
    """Finish curating a batch, locking what it holds, and print it.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    print_batch(batch_service.set_as_locked(uid), json)


def reopen_batch(batch_service: BatchService, uid: UUID, json: bool) -> None:
    """Take a locked batch back into curation and print it.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    print_batch(batch_service.reopen(uid), json)


def store_batch(
    batch_service: BatchService,
    metadata_export_service: MetadataExportService,
    uid: UUID,
) -> Batch:
    """Queue storing the images of a locked batch into a bundle of its own.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    return metadata_export_service.store_batch(uid)


def export_batch(
    batch_service: BatchService,
    metadata_export_service: MetadataExportService,
    uid: UUID,
) -> Batch:
    """Queue the export of the metadata of a batch stored on its own into its
    bundle.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    return metadata_export_service.export_batch(uid)


def delete_batch(
    batch_service: BatchService,
    deletion_service: DeletionService,
    uid: UUID,
    yes: bool,
) -> Batch:
    """Mark a batch as deleting and queue its deletion.

    Raises
    ------
    CliError
        If there is no batch with the uid, or ``yes`` is not given.
    """
    batch = require_batch(batch_service, uid)
    confirm(yes, f"Deleting batch {batch.name} removes it and what it holds.")
    return deletion_service.delete_batch(uid)


def remap_batch(
    batch_service: BatchService, remap_service: RemapService, uid: UUID, json: bool
) -> Batch:
    """Queue applying the mappers of the project to a batch again, and say so.

    Raises
    ------
    CliError
        If there is no batch with the uid.
    """
    require_batch(batch_service, uid)
    batch = remap_service.remap_batch(uid)
    if json:
        print_json(batch)
    else:
        typer.echo(f"Remap of batch {batch.name} queued.")
    return batch


def finish_remap(
    remap_service: RemapService,
    batches: list[Batch],
    waiting: Waiter | None,
    what: str,
) -> None:
    """Wait, if asked, until the remaps queued for the batches are done.

    A remap leaves the status of its batch as it was, so it is the task queue
    that is waited on.

    Raises
    ------
    CliError
        If the remap of a batch failed, or the wait timed out or was stopped.
    """
    if waiting is None or len(batches) == 0:
        return
    waiting.wait(
        lambda: any(remap_service.remapping_is_queued(batch.uid) for batch in batches),
        what,
    )
    failed = [
        batch.name for batch in batches if remap_service.remapping_failed(batch.uid)
    ]
    if failed:
        raise CliError(
            f"Remapping failed for batches {', '.join(failed)}, see slidetap task "
            "list --status failed."
        )


ProjectOption = Annotated[
    UUID | None, typer.Option("--project", help="Only the batches of this project.")
]
StatusOption = Annotated[
    BatchStatusName | None,
    typer.Option(
        "--status",
        metavar="STATUS",
        case_sensitive=False,
        help=(
            "Only the batches in this status: "
            + ", ".join(name.value for name in BatchStatusName)
            + "."
        ),
    ),
]


@app.command("list")
def list_command(
    project: ProjectOption = None,
    status: StatusOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """List the batches, oldest first."""
    with ApplicationContainer.open(db_uri) as container:
        list_batches(
            container.get(BatchService),
            project,
            status.status if status is not None else None,
            json,
        )


@app.command("show")
def show_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Show a batch and how many items of each schema it holds."""
    with ApplicationContainer.open(db_uri) as container:
        show_batch(
            container.get(BatchService),
            container.get(ProjectService),
            container.get(ItemService),
            container.get(SchemaService),
            uid,
            json,
        )


NameArgument = Annotated[str, typer.Argument(help="The name of the batch.")]
InProjectOption = Annotated[
    UUID, typer.Option("--project", help="The project to create the batch in.")
]
FileArgument = Annotated[
    Path,
    typer.Argument(
        exists=True,
        dir_okay=False,
        readable=True,
        help="The file of search criteria, as uploaded in the web app.",
    ),
]
ContentTypeOption = Annotated[
    str | None,
    typer.Option(
        "--content-type",
        help=(
            "The content type of the file. Given by its extension if not: "
            + ", ".join(CONTENT_TYPES)
            + "."
        ),
    ),
]


@app.command("create")
def create_command(
    name: NameArgument,
    project: InProjectOption,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Create a batch in a project."""
    with ApplicationContainer.open(db_uri) as container:
        create_batch(
            container.get(BatchService),
            container.get(ProjectService),
            project,
            name,
            json,
        )


def _finish(
    container: Container, batch: Batch, waiting: Waiter | None, json: bool
) -> None:
    """Print a batch a command queued work for, as :func:`finish_batch` does."""
    finish_batch(
        container.get(BatchService),
        container.get(ProjectService),
        container.get(ItemService),
        container.get(SchemaService),
        batch,
        waiting,
        json,
    )


@app.command("search")
def search_command(
    uid: UUID,
    file: FileArgument,
    content_type: ContentTypeOption = None,
    yes: Yes = False,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Search for the metadata and images of a batch.

    Takes the criteria from a file, as uploaded in the web app. A batch searched
    before is cleared out first, which needs --yes.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = search_batch(
            container.get(BatchService),
            container.get(MetadataImportService),
            uid,
            file,
            content_type,
            yes,
        )
        _finish(container, batch, waiting, json)


@app.command("pre-process")
def pre_process_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Pre-process the images of a searched batch.

    What is not selected is removed from the batch first. With --wait, an image
    that fails makes the command fail.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = pre_process_batch(
            container.get(BatchService), container.get(ImagePipelineService), uid
        )
        _finish(container, batch, waiting, json)


@app.command("process")
def process_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Process the images of a pre-processed batch.

    Post-processes them, as Process in the web app does. What is not selected is
    removed from the batch first. With --wait, an image that fails makes the
    command fail.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = process_batch(
            container.get(BatchService), container.get(ImagePipelineService), uid
        )
        _finish(container, batch, waiting, json)


@app.command("lock")
def lock_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Finish curating a batch and lock what it holds.

    As Complete on a batch in the web app does.
    """
    with ApplicationContainer.open(db_uri) as container:
        lock_batch(container.get(BatchService), uid, json)


@app.command("reopen")
def reopen_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Take a locked batch back into curation."""
    with ApplicationContainer.open(db_uri) as container:
        reopen_batch(container.get(BatchService), uid, json)


@app.command("store")
def store_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Store the images of a locked batch into a bundle of its own.

    Only where the application allows a batch to be exported on its own. After
    this the batch cannot be reopened.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = store_batch(
            container.get(BatchService), container.get(MetadataExportService), uid
        )
        _finish(container, batch, waiting, json)


@app.command("export")
def export_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Export the metadata of a batch stored on its own into its bundle."""
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = export_batch(
            container.get(BatchService), container.get(MetadataExportService), uid
        )
        _finish(container, batch, waiting, json)


@app.command("delete")
def delete_command(
    uid: UUID,
    yes: Yes = False,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Delete a batch and what it holds. Needs --yes."""
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        batch = delete_batch(
            container.get(BatchService), container.get(DeletionService), uid, yes
        )
        _finish(container, batch, waiting, json)


@app.command("remap")
def remap_command(
    uid: UUID,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Apply the mappers of the project to a batch again.

    As Remap on a batch in the web app does: only a batch that is searched,
    pre-processed or processed is remapped, in a project that can be changed.
    With --wait, a remap that fails makes the command fail.
    """
    waiting = waiter(wait, timeout)
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        remap_service = container.get(RemapService)
        batch = remap_batch(container.get(BatchService), remap_service, uid, json)
        finish_remap(
            remap_service, [batch], waiting, f"the remap of batch {batch.name}"
        )
