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
commands need the task queue, which the application's ``cli_container`` gives.
"""

import mimetypes
from enum import StrEnum
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer
from dishka import FromDishka

from slidetap.cli.change import Yes, confirm
from slidetap.cli.context import inject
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
from slidetap.model.batch_status import BUSY_BATCH_STATUSES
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


FAILED_IMAGE_STATUSES = (
    ImageStatus.DOWNLOADING_FAILED,
    ImageStatus.PRE_PROCESSING_FAILED,
    ImageStatus.POST_PROCESSING_FAILED,
    ImageStatus.STORING_FAILED,
)


def failed_images(batch_service: BatchService, batch: Batch) -> dict[str, int]:
    """How many selected images of a batch are in each failed status any is
    in."""
    return {
        image_status.name.lower(): count
        for image_status, count in batch_service.get_image_counts(
            batch.uid, FAILED_IMAGE_STATUSES
        ).items()
    }


def is_busy(batch_service: BatchService, batch: Batch) -> bool:
    """Whether work on a batch is still going on.

    A batch left storing because an image failed to store, with no image left
    to store, is not: it stays storing until the image is retried or deselected.
    """
    if batch.status not in BUSY_BATCH_STATUSES:
        return False
    return batch.status != BatchStatus.IMAGE_STORING or not (
        batch_service.storing_stopped(batch.uid)
    )


def describe_failed_images(failed: dict[str, int]) -> str:
    """Failed images by status, such as "3 images failed: downloading_failed 3"."""
    return f"{sum(failed.values())} images failed: " + ", ".join(
        f"{name} {count}" for name, count in failed.items()
    )


def finish_batch(
    batch_service: BatchService,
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
        return latest is not None and is_busy(batch_service, latest)

    waiter.wait(is_running, f"batch {batch.name}")
    if latest is None:
        if json:
            print_json(None)
        else:
            typer.echo(f"Batch {batch.name} is deleted.")
        return
    print_batch(latest, json)
    failed = failed_images(batch_service, latest)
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
@inject
def list_command(
    batch_service: FromDishka[BatchService],
    project: ProjectOption = None,
    status: StatusOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """List the batches, oldest first."""
    batches = sorted(
        batch_service.get_all(
            project_uid=project,
            status=status.status if status is not None else None,
        ),
        key=lambda batch: batch.created,
    )
    if json:
        print_json(batches)
        return
    print_table(BATCH_HEADERS, batch_rows(batches))


@app.command("show")
@inject
def show_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    project_service: FromDishka[ProjectService],
    item_service: FromDishka[ItemService],
    schema_service: FromDishka[SchemaService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Show a batch and how many items of each schema it holds."""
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
@inject
def create_command(
    name: NameArgument,
    project: InProjectOption,
    batch_service: FromDishka[BatchService],
    project_service: FromDishka[ProjectService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Create a batch in a project."""
    if project_service.get_optional(project) is None:
        raise CliError(f"No project {project}.")
    print_batch(batch_service.create(BatchCreate(name=name, project_uid=project)), json)


@app.command("search")
@inject
def search_command(
    uid: UUID,
    file: FileArgument,
    batch_service: FromDishka[BatchService],
    metadata_import_service: FromDishka[MetadataImportService],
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
    batch = require_batch(batch_service, uid)
    if batch.status != BatchStatus.INITIALIZED:
        confirm(yes, f"Searching batch {batch.name} again clears out what it holds.")
    with file.open("rb") as stream:
        searched = metadata_import_service.search(
            uid, File(file.name, content_type or content_type_of(file), stream)
        )
    finish_batch(batch_service, searched, waiting, json)


@app.command("pre-process")
@inject
def pre_process_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    image_pipeline_service: FromDishka[ImagePipelineService],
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
    require_batch(batch_service, uid)
    batch = image_pipeline_service.pre_process_batch(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    finish_batch(batch_service, batch, waiting, json)


@app.command("process")
@inject
def process_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    image_pipeline_service: FromDishka[ImagePipelineService],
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
    require_batch(batch_service, uid)
    batch = image_pipeline_service.export(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    finish_batch(batch_service, batch, waiting, json)


@app.command("lock")
@inject
def lock_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Finish curating a batch and lock what it holds.

    As Complete on a batch in the web app does.
    """
    require_batch(batch_service, uid)
    print_batch(batch_service.set_as_locked(uid), json)


@app.command("reopen")
@inject
def reopen_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Take a locked batch back into curation."""
    require_batch(batch_service, uid)
    print_batch(batch_service.reopen(uid), json)


@app.command("store")
@inject
def store_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    metadata_export_service: FromDishka[MetadataExportService],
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
    require_batch(batch_service, uid)
    batch = metadata_export_service.store_batch(uid)
    finish_batch(batch_service, batch, waiting, json)


@app.command("export")
@inject
def export_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    metadata_export_service: FromDishka[MetadataExportService],
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Export the metadata of a batch stored on its own into its bundle."""
    waiting = waiter(wait, timeout)
    require_batch(batch_service, uid)
    batch = metadata_export_service.export_batch(uid)
    finish_batch(batch_service, batch, waiting, json)


@app.command("delete")
@inject
def delete_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    deletion_service: FromDishka[DeletionService],
    yes: Yes = False,
    wait: WaitOption = False,
    timeout: TimeoutOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Delete a batch and what it holds. Needs --yes."""
    waiting = waiter(wait, timeout)
    batch = require_batch(batch_service, uid)
    confirm(yes, f"Deleting batch {batch.name} removes it and what it holds.")
    deleting = deletion_service.delete_batch(uid)
    finish_batch(batch_service, deleting, waiting, json)


@app.command("remap")
@inject
def remap_command(
    uid: UUID,
    batch_service: FromDishka[BatchService],
    remap_service: FromDishka[RemapService],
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
    require_batch(batch_service, uid)
    batch = remap_service.remap_batch(uid)
    if json:
        print_json(batch)
    else:
        typer.echo(f"Remap of batch {batch.name} queued.")
    finish_remap(remap_service, [batch], waiting, f"the remap of batch {batch.name}")
