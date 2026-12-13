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

"""``slidetap batch``: the batches of the projects, for looking at."""

from enum import StrEnum
from typing import Annotated
from uuid import UUID

import typer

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
from slidetap.model import Batch, BatchStatus, ImageSchema, ImageStatus
from slidetap.model.base_model import CamelCaseBaseModel
from slidetap.services import BatchService, ItemService, ProjectService, SchemaService

app = typer.Typer(help="Look at the batches.", no_args_is_help=True)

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
    batch = batch_service.get_optional(uid)
    if batch is None:
        raise CliError(f"No batch {uid}.")
    dataset_uid = project_service.get(batch.project_uid).dataset_uid
    counts = count_items(item_service, schema_service, dataset_uid, batch.uid)
    if json:
        print_json({"batch": batch, "items": counts})
        return
    print_record(
        [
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
    )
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
