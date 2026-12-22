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

"""The ``slidetap`` command, which holds every command group of SlideTap and
those the installed applications add.

An application adds a group of its own as an entry point in the
``slidetap.cli`` group, naming a :class:`typer.Typer`::

    [project.entry-points."slidetap.cli"]
    skin = "ro_slidetap_skin.cli:app"

which is then run as ``slidetap skin ...``. A group that cannot be loaded, or
that takes the name of a group of SlideTap, is left out with a warning, so
that one broken application cannot stop ``slidetap db upgrade``.
"""

import sys
from importlib.metadata import EntryPoint, entry_points

import typer
from typer.main import get_command

from slidetap.cli.batch import app as batch_app
from slidetap.cli.errors import CliError, ExitCode
from slidetap.cli.item import app as item_app
from slidetap.cli.mappers import app as mappers_app
from slidetap.cli.project import app as project_app
from slidetap.cli.task import app as task_app
from slidetap.external_interfaces import FileParseError
from slidetap.migrations.cli import app as db_app
from slidetap.model import NotAllowedActionError, NotFoundError

ENTRY_POINT_GROUP = "slidetap.cli"


def create_app() -> typer.Typer:
    """Create the ``slidetap`` command with the groups of SlideTap and of the
    installed applications."""
    app = typer.Typer(
        help=(
            "Inspect, repair and run SlideTap. Works on the application "
            "SLIDETAP_TASK_APP names and the database SLIDETAP_DBURI names."
        ),
        no_args_is_help=True,
        add_completion=False,
    )
    groups = {
        "db": db_app,
        "mappers": mappers_app,
        "project": project_app,
        "batch": batch_app,
        "item": item_app,
        "task": task_app,
    }
    for name, group in groups.items():
        app.add_typer(group, name=name)
    for name, group in load_plugins(set(groups)):
        app.add_typer(group, name=name)
    return app


def load_plugins(taken: set[str]) -> list[tuple[str, typer.Typer]]:
    """The command groups the installed applications add.

    Parameters
    ----------
    taken: set[str]
        The names of the groups of SlideTap, which no application may take.

    Returns
    -------
    list[tuple[str, typer.Typer]]
        The name and group of every application group that loaded.
    """
    groups: list[tuple[str, typer.Typer]] = []
    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        group = _load_plugin(entry_point, taken)
        if group is not None:
            groups.append((entry_point.name, group))
            taken = taken | {entry_point.name}
    return groups


def _load_plugin(entry_point: EntryPoint, taken: set[str]) -> typer.Typer | None:
    """The group an entry point names, or None with a warning if it cannot be
    added."""
    if entry_point.name in taken:
        _warn(f"Left out the command group {entry_point.name}: the name is taken.")
        return None
    try:
        group = entry_point.load()
    except Exception as error:
        _warn(
            f"Left out the command group {entry_point.name}: "
            f"{type(error).__name__}: {error}"
        )
        return None
    if not isinstance(group, typer.Typer):
        _warn(
            f"Left out the command group {entry_point.name}: "
            f"{entry_point.value} is no typer.Typer."
        )
        return None
    return group


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def main(arguments: list[str] | None = None) -> int:
    """Run the ``slidetap`` command and return its exit code.

    Click reports a usage error, and ends a command, by ``SystemExit``. A
    :class:`CliError`, a refusal by SlideTap, something it cannot find or a file
    it cannot read is said on stderr without a traceback. Anything else is a
    fault, and its traceback is shown.
    """
    command = get_command(create_app())
    try:
        command.main(args=arguments, prog_name="slidetap")
    except SystemExit as ended:
        if ended.code is None:
            return ExitCode.OK
        if isinstance(ended.code, int):
            return ended.code
        print(ended.code, file=sys.stderr)
        return ExitCode.FAILED
    except CliError as error:
        print(f"Error: {error}", file=sys.stderr)
        return error.exit_code
    except NotAllowedActionError as error:
        print(f"Refused: {error}", file=sys.stderr)
        return ExitCode.REFUSED
    except NotFoundError as error:
        print(f"Error: {error}", file=sys.stderr)
        return ExitCode.FAILED
    except FileParseError as error:
        print(f"Error: Could not read the file: {error}", file=sys.stderr)
        return ExitCode.FAILED
    return ExitCode.OK


def run() -> None:
    """The entry point of the ``slidetap`` script."""
    sys.exit(main())
