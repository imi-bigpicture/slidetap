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

"""The container of the application a command works on.

The application is the package ``SLIDETAP_TASK_APP`` names, as for
``slidetap-task-worker``. Its ``container`` module has a ``create_container()``
that gives the application's services and configuration, which is enough for
a command that reads or repairs what is stored.

A command that queues work needs the task queue as well: the Procrastinate app
and the services that defer to it. Those are given to ``create_container`` as
further providers, so an application whose ``create_container`` takes none
cannot run such a command, and is told so.
"""

import importlib
import inspect
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import ModuleType

from dishka import Container
from procrastinate import App as TaskApp

from slidetap.cli.errors import CliError


class ApplicationContainer:
    """Opens the container of the application ``SLIDETAP_TASK_APP`` names."""

    @classmethod
    @contextmanager
    def open(cls, db_uri: str = "", with_queue: bool = False) -> Iterator[Container]:
        """Open the container of the application, and close it after.

        Parameters
        ----------
        db_uri: str
            The database to work on. The container reads it from
            ``SLIDETAP_DBURI``, so a URI given is put there.
        with_queue: bool
            Whether the command queues work, and so needs the task queue open.

        Yields
        ------
        Container
            The container of the application.

        Raises
        ------
        CliError
            If ``SLIDETAP_TASK_APP`` is not set, or if the command queues work
            and the application's container cannot be given the task queue.
        """
        if db_uri:
            os.environ["SLIDETAP_DBURI"] = db_uri
        create_container = cls._create_container(cls._container_module())
        if not with_queue:
            container = create_container()
            try:
                yield container
            finally:
                container.close()
            return
        if not cls._accepts_providers(create_container):
            raise CliError(
                "The create_container() of this application takes no providers, so "
                "it cannot be given the task queue that this command needs."
            )
        # Imported here so that commands that queue nothing load no task layer.
        from slidetap.orchestration import OrchestrationProvider
        from slidetap.task import ProcrastinateAppProvider

        container = create_container(
            ProcrastinateAppProvider(), OrchestrationProvider()
        )
        try:
            task_app = container.get(TaskApp)
            task_app.open()
            try:
                yield container
            finally:
                task_app.close()
        finally:
            container.close()

    @staticmethod
    def _container_module() -> ModuleType:
        """The ``container`` module of the application."""
        package = os.environ.get("SLIDETAP_TASK_APP")
        if not package:
            raise CliError(
                "No application. Set SLIDETAP_TASK_APP to the package of the "
                "application, as for slidetap-task-worker."
            )
        return importlib.import_module(f"{package}.container")

    @staticmethod
    def _create_container(module: ModuleType) -> Callable[..., Container]:
        """The ``create_container`` of a container module."""
        create_container = getattr(module, "create_container", None)
        if create_container is None:
            raise CliError(f"{module.__name__} has no create_container().")
        return create_container

    @staticmethod
    def _accepts_providers(create_container: Callable[..., Container]) -> bool:
        """Whether ``create_container`` takes further providers as arguments."""
        return any(
            parameter.kind is inspect.Parameter.VAR_POSITIONAL
            for parameter in inspect.signature(create_container).parameters.values()
        )


__all__ = ["ApplicationContainer"]
