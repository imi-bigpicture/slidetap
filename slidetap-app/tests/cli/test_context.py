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

import os
from pathlib import Path
from types import ModuleType

import pytest
from decoy import Decoy, matchers
from dishka import Container, Provider
from procrastinate import App as TaskApp

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import CliError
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


def container_module(create_container: object) -> ModuleType:
    module = ModuleType("application.container")
    module.create_container = create_container  # type: ignore[attr-defined]
    return module


@pytest.fixture
def application(monkeypatch: pytest.MonkeyPatch) -> None:
    """An application named by SLIDETAP_TASK_APP, put back after the test."""
    monkeypatch.setenv("SLIDETAP_TASK_APP", "application")
    monkeypatch.setenv("SLIDETAP_DBURI", "postgresql://set/before")


@pytest.mark.usefixtures("application")
class TestApplicationContainer:
    def test_without_queue_the_container_is_created_bare_and_closed(
        self, decoy: Decoy, monkeypatch: pytest.MonkeyPatch
    ):
        # Arrange
        container = decoy.mock(cls=Container)

        def create_container() -> Container:
            return container

        monkeypatch.setattr(
            ApplicationContainer,
            "_container_module",
            staticmethod(lambda: container_module(create_container)),
        )

        # Act
        with ApplicationContainer.open() as opened:
            # Assert
            assert opened is container
            decoy.verify(container.close(), times=0)
        decoy.verify(container.close(), times=1)

    def test_a_database_given_is_put_where_the_container_reads_it(
        self, decoy: Decoy, monkeypatch: pytest.MonkeyPatch
    ):
        # Arrange
        container = decoy.mock(cls=Container)
        monkeypatch.setattr(
            ApplicationContainer,
            "_container_module",
            staticmethod(lambda: container_module(lambda: container)),
        )

        # Act
        with ApplicationContainer.open("postgresql://given/here"):
            # Assert
            assert os.environ["SLIDETAP_DBURI"] == "postgresql://given/here"

    def test_with_queue_the_task_queue_is_given_and_opened(
        self, decoy: Decoy, monkeypatch: pytest.MonkeyPatch
    ):
        # Arrange
        container = decoy.mock(cls=Container)
        task_app = decoy.mock(cls=TaskApp)
        decoy.when(container.get(TaskApp)).then_return(task_app)
        given: list[Provider] = []

        def create_container(*providers: Provider) -> Container:
            given.extend(providers)
            return container

        monkeypatch.setattr(
            ApplicationContainer,
            "_container_module",
            staticmethod(lambda: container_module(create_container)),
        )

        # Act
        with ApplicationContainer.open(with_queue=True):
            # Assert
            decoy.verify(task_app.open(), times=1)
            decoy.verify(task_app.close(), times=0)
        assert [type(provider) for provider in given] == [
            ProcrastinateAppProvider,
            OrchestrationProvider,
        ]
        decoy.verify(task_app.close(), times=1)
        decoy.verify(container.close(), times=1)

    def test_with_queue_a_container_taking_no_providers_is_refused(
        self, decoy: Decoy, monkeypatch: pytest.MonkeyPatch
    ):
        # Arrange
        container = decoy.mock(cls=Container)
        monkeypatch.setattr(
            ApplicationContainer,
            "_container_module",
            staticmethod(lambda: container_module(lambda: container)),
        )

        # Act & Assert
        with (
            pytest.raises(CliError, match="takes no providers"),
            ApplicationContainer.open(with_queue=True),
        ):
            pass
        decoy.verify(container.get(matchers.Anything()), times=0)

    def test_the_container_is_closed_when_the_command_fails(
        self, decoy: Decoy, monkeypatch: pytest.MonkeyPatch
    ):
        # Arrange
        container = decoy.mock(cls=Container)
        monkeypatch.setattr(
            ApplicationContainer,
            "_container_module",
            staticmethod(lambda: container_module(lambda: container)),
        )

        # Act
        with pytest.raises(RuntimeError), ApplicationContainer.open():
            raise RuntimeError("The command failed.")

        # Assert
        decoy.verify(container.close(), times=1)


def test_without_an_application_it_says_how_to_name_one(
    monkeypatch: pytest.MonkeyPatch,
):
    # Arrange
    monkeypatch.delenv("SLIDETAP_TASK_APP", raising=False)

    # Act & Assert
    with (
        pytest.raises(CliError, match="SLIDETAP_TASK_APP"),
        ApplicationContainer.open(),
    ):
        pass


def test_a_container_module_without_create_container_is_named(
    monkeypatch: pytest.MonkeyPatch,
):
    # Arrange
    monkeypatch.setattr(
        ApplicationContainer,
        "_container_module",
        staticmethod(lambda: ModuleType("application.container")),
    )

    # Act & Assert
    with (
        pytest.raises(CliError, match="application.container has no"),
        ApplicationContainer.open(),
    ):
        pass


@pytest.mark.parametrize(
    "service_type",
    [
        ImagePipelineService,
        MetadataExportService,
        MetadataImportService,
        TaskQueueService,
    ],
)
def test_an_application_container_gives_the_orchestration_services(
    database_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_type: type,
):
    """The container of an application, given the task queue as a command
    that queues work gives it, has every service such a command needs."""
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
