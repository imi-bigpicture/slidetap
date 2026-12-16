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

"""The container of the application a command works on, and the services a
command is given from it.

The application is the package ``SLIDETAP_TASK_APP`` names, as for
``slidetap-task-worker``. As it builds the containers of its web app and task
app, it builds the one of its commands, with ``create_container()`` in its
``cli_container`` module. That adds what the commands need to the shared
services, such as the task queue for those that queue work::

    def create_container() -> Container:
        return container.create_container(
            ProcrastinateAppProvider(), OrchestrationProvider(), OpenedTaskAppProvider()
        )

An application without a ``cli_container`` module is given the container of
``create_container()`` in its ``container`` module, as ``slidetap mappers
set-up`` is, which runs the commands that read or repair what is stored.

A command names the services it needs, as a route of the web app does, and
:func:`inject` gives them from the container of the application::

    @app.command("show")
    @inject
    def show_command(
        uid: UUID, item_service: FromDishka[ItemService], db_uri: DbUri = ""
    ) -> None:
        ...

The container is opened for the command, on the database ``--db-uri`` gives if
it is given, and closed when the command ends.
"""

import functools
import importlib
import importlib.util
import inspect
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from dishka import Container, Provider, Scope, decorate
from dishka.exceptions import NoFactoryError
from dishka.integrations.base import wrap_injection
from procrastinate import App as TaskApp

from slidetap.cli.errors import CliError


class OpenedTaskAppProvider(Provider):
    """Opens the Procrastinate app when it is first given, and closes it with
    the container, so that a command that does not use the task queue does not
    connect to it."""

    def __init__(self):
        super().__init__(scope=Scope.APP)

    @decorate
    def opened(self, task_app: TaskApp) -> Iterator[TaskApp]:
        task_app.open()
        try:
            yield task_app
        finally:
            task_app.close()


class ApplicationContainer:
    """Opens the container of the commands of the application
    ``SLIDETAP_TASK_APP`` names."""

    @classmethod
    @contextmanager
    def open(cls, db_uri: str = "") -> Iterator[Container]:
        """Open the container of the application's commands, and close it after.

        Parameters
        ----------
        db_uri: str
            The database to work on. The container reads it from
            ``SLIDETAP_DBURI``, so a URI given is put there.

        Yields
        ------
        Container
            The container of the application's commands.

        Raises
        ------
        CliError
            If ``SLIDETAP_TASK_APP`` is not set.
        """
        if db_uri:
            os.environ["SLIDETAP_DBURI"] = db_uri
        container = cls._create_container()()
        try:
            yield container
        finally:
            container.close()

    @staticmethod
    def _create_container() -> Callable[[], Container]:
        """The ``create_container`` of the application's ``cli_container``
        module, or else of its ``container`` module."""
        package = os.environ.get("SLIDETAP_TASK_APP")
        if not package:
            raise CliError(
                "No application. Set SLIDETAP_TASK_APP to the package of the "
                "application, as for slidetap-task-worker."
            )
        name = f"{package}.cli_container"
        if importlib.util.find_spec(name) is None:
            name = f"{package}.container"
        return importlib.import_module(name).create_container


_container: ContextVar[Container] = ContextVar("slidetap_cli_container")


def inject[Result](command: Callable[..., Result]) -> Callable[..., Result]:
    """Give a command the services it names with ``FromDishka``, from the
    container of the application's commands, opened for the command.

    Put under ``@app.command()``. The command's ``db_uri`` option, if it has
    one, names the database. A service the container does not give is refused
    with a :class:`CliError` that names it.
    """
    injected = wrap_injection(
        func=command,
        container_getter=lambda _, __: _container.get(),
        remove_depends=True,
        is_async=False,
    )

    @functools.wraps(command)
    def run(*args: Any, **kwargs: Any) -> Result:
        db_uri = kwargs.get("db_uri")
        with ApplicationContainer.open(
            db_uri if isinstance(db_uri, str) else ""
        ) as container:
            token = _container.set(container)
            try:
                return injected(*args, **kwargs)
            except NoFactoryError as error:
                missing = getattr(error.requested.type_hint, "__name__", "a service")
                raise CliError(
                    f"The application does not give {missing}, which this command "
                    "needs. Its cli_container module gives the commands what they "
                    "need, such as the task queue."
                ) from error
            finally:
                _container.reset(token)

    run.__signature__ = inspect.signature(injected)  # type: ignore[attr-defined]
    return run


__all__ = ["ApplicationContainer", "OpenedTaskAppProvider", "inject"]
