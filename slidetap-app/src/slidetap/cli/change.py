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

"""How a command changes what is stored: in one transaction, as a dry run
unless told to apply it.

A command that writes runs its work inside :func:`change`::

    @app.command()
    def remap(project_uid: UUID, apply: Apply = False) -> None:
        with ApplicationContainer.open() as container:
            with change(container, "remap", apply) as run:
                remapped = run.get(MapperService).remap_project(
                    project_uid, run.session
                )
                print(f"{remapped} item(s) remapped.")

Without ``--apply`` the work is done and rolled back, so that what it reports
is what an applied run would do. With it, a snapshot of the database is taken
first, which ``slidetap db snapshot restore`` puts back, and the work is
committed.

A command that hands its work to the task queue cannot roll it back, so it
acts at once. One that removes or clears out what is stored asks for
:data:`Yes` instead, and is refused by :func:`confirm` without it.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, TypeVar

import typer
from dishka import Container
from sqlalchemy.orm import Session

from slidetap.cli.errors import CliError
from slidetap.migrations.snapshot import DatabaseSnapshots
from slidetap.services import DatabaseService

Apply = Annotated[
    bool,
    typer.Option(
        "--apply",
        help="Commit the change. Without it the change is made and rolled back.",
    ),
]

NoSnapshot = Annotated[
    bool,
    typer.Option(
        "--no-snapshot",
        help="Apply without taking a snapshot of the database first.",
    ),
]

Yes = Annotated[
    bool,
    typer.Option("--yes", help="Confirm removing or clearing out what is stored."),
]

ServiceType = TypeVar("ServiceType")


def confirm(yes: bool, consequence: str) -> None:
    """Refuse a command that removes or clears out what is stored unless it
    was given ``--yes``.

    Parameters
    ----------
    yes: bool
        Whether the command was given ``--yes``.
    consequence: str
        What the command would do, said as a sentence.

    Raises
    ------
    CliError
        If the command was not given ``--yes``.
    """
    if not yes:
        raise CliError(f"{consequence} Pass --yes to go ahead.")


class ChangeRun:
    """The services and session of a change, which commits or rolls back as
    one."""

    def __init__(self, container: Container, session: Session, apply: bool):
        self._container = container
        self.session = session
        self.apply = apply

    def get(self, service_type: type[ServiceType]) -> ServiceType:
        """A service of the application, to pass ``session`` to."""
        return self._container.get(service_type)


@contextmanager
def change(
    container: Container, label: str, apply: bool, snapshot: bool = True
) -> Iterator[ChangeRun]:
    """Run a change in one transaction, committed only if applied.

    Parameters
    ----------
    container: Container
        The container of the application.
    label: str
        What the change is, named in the snapshot taken before it.
    apply: bool
        Whether to commit the change, rather than roll it back.
    snapshot: bool
        Whether to take a snapshot of the database before an applied change.

    Yields
    ------
    ChangeRun
        The services and session to make the change with.
    """
    if apply and snapshot:
        try:
            snapshots = DatabaseSnapshots(
                os.environ["SLIDETAP_DBURI"],
                DatabaseSnapshots.folder_from_environment(),
            )
        except ValueError as error:
            raise CliError(f"{error} Or pass --no-snapshot.") from error
        taken = snapshots.create(f"before-{label}")
        print(f"Snapshot {taken.name} taken first.")
    database_service = container.get(DatabaseService)
    with database_service.get_session(commit=False) as session:
        yield ChangeRun(container, session, apply)
        if apply:
            session.commit()
            print("Applied.")
        else:
            session.rollback()
            print("Dry run: rolled back. Run again with --apply.")
