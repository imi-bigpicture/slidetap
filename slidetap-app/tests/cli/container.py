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

"""The container of the application the CLI tests name by SLIDETAP_TASK_APP,
and one giving stand-ins for the services of a command."""

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

import pytest
from dishka import Container, Provider, Scope, make_container
from slidetap_example import (
    ExampleImageImportInterface,
    ExampleImagePreProcessor,
    ExampleMapperInjector,
    ExampleMetadataExportInterface,
    ExampleMetadataImportInterface,
)
from slidetap_example.config import ExampleConfig
from slidetap_example.schema import ExampleSchemaInterface

from slidetap import BaseProvider
from slidetap.cli.context import ApplicationContainer
from slidetap.config import DatabaseConfig
from slidetap.service_provider import ConfigProvider


def create_container(*providers: Provider) -> Container:
    """Create a container of the example application, reading the database
    from SLIDETAP_DBURI as an application does, with any further providers."""
    base_provider = BaseProvider(
        schema_interface=ExampleSchemaInterface,
        metadata_export_interface=ExampleMetadataExportInterface,
        metadata_import_interface=ExampleMetadataImportInterface,
        image_import_interface=ExampleImageImportInterface,
        mapper_injector=ExampleMapperInjector,
    )
    base_provider.provide(ExampleImagePreProcessor)
    config_provider = ConfigProvider(
        database_config=lambda: DatabaseConfig(os.environ["SLIDETAP_DBURI"], False)
    )
    config_provider.provide(ExampleConfig.parse, provides=ExampleConfig)
    return make_container(base_provider, config_provider, *providers)


def serve(
    monkeypatch: pytest.MonkeyPatch, services: Mapping[type, object]
) -> list[str]:
    """Have the commands given the services, by their types, instead of those of
    the application. Gives the database each command opened, as it was given.
    """
    opened: list[str] = []

    @contextmanager
    def open_container(db_uri: str = "") -> Iterator[Container]:
        opened.append(db_uri)
        provider = Provider(scope=Scope.APP)
        for service_type in services:
            provider.from_context(provides=service_type, scope=Scope.APP)
        container = make_container(provider, context=dict(services))
        try:
            yield container
        finally:
            container.close()

    monkeypatch.setattr(ApplicationContainer, "open", open_container)
    return opened
