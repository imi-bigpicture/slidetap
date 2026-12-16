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
command is given from it."""

import os
from pathlib import Path

import pytest
import typer
from decoy import Decoy
from dishka import Container, FromDishka, Provider, Scope, make_container
from procrastinate import App as TaskApp
from typer.core import TyperGroup
from typer.main import get_command

from slidetap.cli.context import ApplicationContainer, OpenedTaskAppProvider, inject
from slidetap.cli.errors import CliError
from slidetap.migrations.cli import DbUri
from slidetap.orchestration import (
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
    OrchestrationProvider,
    TaskQueueService,
)
from slidetap.task import ProcrastinateAppProvider
from tests.cli.container import create_container

pytestmark = pytest.mark.unittest

CONTAINER = """
from dishka import Container, Provider, Scope, make_container


def create_container() -> Container:
    provider = Provider(scope=Scope.APP)
    provider.provide(lambda: "{name}", provides=str)
    return make_container(provider)
"""


@pytest.fixture
def package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder of an application package that SLIDETAP_TASK_APP names, put
    back after the test."""
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("SLIDETAP_TASK_APP", f"application_{tmp_path.name}")
    folder = tmp_path / f"application_{tmp_path.name}"
    folder.mkdir()
    (folder / "__init__.py").write_text("")
    return folder


class TestApplicationContainer:
    @pytest.mark.parametrize(
        ["modules", "expected"],
        [
            (["container", "cli_container"], "cli_container"),
            (["container"], "container"),
        ],
    )
    def test_the_container_is_that_of_cli_container_or_else_container(
        self, package: Path, modules: list[str], expected: str
    ):
        # Arrange
        for module in modules:
            (package / f"{module}.py").write_text(CONTAINER.format(name=module))

        # Act
        with ApplicationContainer.open() as container:
            # Assert
            assert container.get(str) == expected


class TestOpenedTaskAppProvider:
    def test_the_task_app_is_opened_when_first_given_and_closed_with_the_container(
        self, decoy: Decoy
    ):
        # Arrange
        task_app = decoy.mock(cls=TaskApp)
        provider = Provider(scope=Scope.APP)
        provider.provide(lambda: task_app, provides=TaskApp)
        container = make_container(provider, OpenedTaskAppProvider())

        # Act
        container.get(TaskApp)
        container.get(TaskApp)

        # Assert
        decoy.verify(task_app.open(), times=1)
        decoy.verify(task_app.close(), times=0)
        container.close()
        decoy.verify(task_app.close(), times=1)

    def test_a_task_app_never_given_is_never_opened(self, decoy: Decoy):
        # Arrange
        task_app = decoy.mock(cls=TaskApp)
        provider = Provider(scope=Scope.APP)
        provider.provide(lambda: task_app, provides=TaskApp)
        container = make_container(provider, OpenedTaskAppProvider())

        # Act
        container.close()

        # Assert
        decoy.verify(task_app.open(), times=0)


class Greeter:
    def greet(self, name: str) -> str:
        return f"Hello {name}"


def greeting_app() -> typer.Typer:
    """A command group of one command given a service the application gives,
    and one given a service it does not."""
    app = typer.Typer()

    @app.command()
    @inject
    def greet(name: str, greeter: FromDishka[Greeter], db_uri: DbUri = "") -> None:
        typer.echo(greeter.greet(name))

    @app.command()
    @inject
    def queue(task_app: FromDishka[TaskApp]) -> None:
        typer.echo(task_app)

    return app


def run_command(app: typer.Typer, *arguments: str) -> None:
    get_command(app).main(list(arguments), standalone_mode=False)


class TestInject:
    @pytest.fixture
    def created(self, monkeypatch: pytest.MonkeyPatch) -> list[Container]:
        """The application gives a greeter. Gives each container it created."""
        monkeypatch.setenv("SLIDETAP_DBURI", "postgresql://set/before")
        created: list[Container] = []

        def create_container() -> Container:
            provider = Provider(scope=Scope.APP)
            provider.provide(Greeter)
            container = make_container(provider)
            created.append(container)
            return container

        monkeypatch.setattr(
            ApplicationContainer,
            "_create_container",
            staticmethod(lambda: create_container),
        )
        return created

    def test_a_command_is_given_the_service_it_names(
        self, created: list[Container], capsys: pytest.CaptureFixture[str]
    ):
        # Act
        run_command(greeting_app(), "greet", "world")

        # Assert
        assert capsys.readouterr().out == "Hello world\n"
        assert len(created) == 1

    def test_a_service_given_is_not_an_option(self):
        # Act
        group = get_command(greeting_app())
        assert isinstance(group, TyperGroup)
        options = [parameter.name for parameter in group.commands["greet"].params]

        # Assert
        assert options == ["name", "db_uri"]

    def test_the_database_given_is_where_the_container_reads_it(
        self, created: list[Container]
    ):
        # Act
        run_command(greeting_app(), "greet", "world", "--db-uri", "postgresql://given")

        # Assert
        assert os.environ["SLIDETAP_DBURI"] == "postgresql://given"

    def test_a_service_the_application_does_not_give_is_named(
        self, created: list[Container]
    ):
        # Act & Assert
        with pytest.raises(CliError, match="does not give App"):
            run_command(greeting_app(), "queue")


@pytest.mark.parametrize(
    "service_type",
    [
        ImagePipelineService,
        MetadataExportService,
        MetadataImportService,
        TaskQueueService,
    ],
)
def test_the_orchestration_providers_give_the_services_that_queue_work(
    database_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_type: type,
):
    """SlideTap's orchestration and task queue providers, added to the shared
    providers as an application's cli_container adds them, give every service a
    command that queues work needs. Built on the test application's shared
    container, without the provider that opens the Procrastinate app, which
    connects."""
    # Arrange
    config = tmp_path / "config.yaml"
    config.write_text("{}")
    monkeypatch.setenv("SLIDETAP_CONFIG_FILE", str(config))
    monkeypatch.setenv("SLIDETAP_DBURI", database_uri)
    monkeypatch.setenv("SLIDETAP_STORAGE", str(tmp_path / "storage"))
    container = create_container(ProcrastinateAppProvider(), OrchestrationProvider())

    # Act
    try:
        service = container.get(service_type)
    finally:
        container.close()

    # Assert
    assert isinstance(service, service_type)
