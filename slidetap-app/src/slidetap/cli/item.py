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

"""``slidetap item``: one item, for looking at."""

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
from slidetap.model import AnyItem, Image
from slidetap.services import ItemService, SchemaService

app = typer.Typer(help="Look at the items.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Look at the items."""


def item_fields(item: AnyItem, schema_name: str) -> list[tuple[str, object]]:
    """The fields of an item worth reading at a glance."""
    fields: list[tuple[str, object]] = [
        ("uid", item.uid),
        ("identifier", item.identifier),
        ("name", item.name),
        ("pseudonym", item.pseudonym),
        ("external identifier", item.external_identifier),
        ("schema", schema_name),
        ("batch", item.batch_uid),
        ("dataset", item.dataset_uid),
        ("selected", item.selected),
        ("valid", item.valid),
        ("valid attributes", item.valid_attributes),
        ("valid relations", item.valid_relations),
        ("valid pseudonym", item.valid_pseudonym),
        ("pending", item.pending),
        ("review status", item.review_status),
        ("comment", item.comment),
    ]
    if isinstance(item, Image):
        fields.extend(
            [
                ("image status", item.status),
                ("status message", item.status_message),
                ("status updated", item.status_updated),
                ("files", len(item.files)),
            ]
        )
    return fields


def show_item(
    item_service: ItemService, schema_service: SchemaService, uid: UUID, json: bool
) -> None:
    """Print an item and its attributes.

    Raises
    ------
    CliError
        If there is no item with the uid.
    """
    item = item_service.get_optional(uid)
    if item is None:
        raise CliError(f"No item {uid}.")
    if json:
        print_json(item)
        return
    schema = schema_service.root_of_dataset(item.dataset_uid).items.get(item.schema_uid)
    schema_name = schema.display_name if schema is not None else str(item.schema_uid)
    print_record(item_fields(item, schema_name))
    print_heading("Attributes")
    print_table(
        ("tag", "value"),
        [
            (tag, attribute.display_value)
            for tag, attribute in sorted(item.attributes.items())
        ],
    )


@app.command("show")
def show_command(uid: UUID, db_uri: DbUri = "", json: Json = False) -> None:
    """Show an item and its attributes."""
    with ApplicationContainer.open(db_uri) as container:
        show_item(container.get(ItemService), container.get(SchemaService), uid, json)
