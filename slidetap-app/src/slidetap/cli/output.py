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

"""How a command prints what it read: columns for reading, or JSON for another
program with ``--json``.

The JSON has the field names of the web API, in camel case, so that a program
reading the command and one reading the API read the same thing.
"""

import datetime
import json
from collections.abc import Iterable, Sequence
from enum import Enum
from typing import Annotated, Any

import typer
from pydantic import BaseModel

Json = Annotated[
    bool,
    typer.Option("--json", help="Print JSON, for another program to read."),
]


def as_json(value: Any) -> Any:
    """A value as JSON can hold it, models by their camel case field names."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    if isinstance(value, dict):
        return {key: as_json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [as_json(item) for item in value]
    return value


def print_json(value: Any) -> None:
    """Print a value as indented JSON."""
    typer.echo(json.dumps(as_json(value), indent=2))


def cell(value: Any) -> str:
    """A value as one cell of a table or one field of a record."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, Enum):
        return str(value.name).lower()
    if isinstance(value, datetime.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value)


def print_table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    """Print rows in columns as wide as their widest cell, or that there are
    none."""
    cells = [[cell(value) for value in row] for row in rows]
    if len(cells) == 0:
        typer.echo("None.")
        return
    widths = [
        max(len(header), *(len(row[column]) for row in cells))
        for column, header in enumerate(headers)
    ]
    for row in [list(headers), *cells]:
        typer.echo(
            "  ".join(
                value.ljust(width) for value, width in zip(row, widths, strict=True)
            ).rstrip()
        )


def print_record(fields: Sequence[tuple[str, Any]]) -> None:
    """Print named values one per line, the names aligned."""
    width = max(len(name) for name, _ in fields)
    for name, value in fields:
        typer.echo(f"{name.ljust(width)}  {cell(value)}")


def print_heading(heading: str) -> None:
    """Print a heading for the next part of a record, after an empty line."""
    typer.echo("")
    typer.echo(f"{heading}:")
