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

"""Which commands need the task queue, by the services they are given: those
that do not also run for an application whose ``create_container()`` takes no
further providers."""

import typing
from collections.abc import Callable, Iterator

import pytest
import typer
from dishka import FromDishka
from typer.models import CommandInfo

from slidetap.cli.main import create_app
from slidetap.orchestration import OrchestrationProvider
from slidetap.task import ProcrastinateAppProvider

pytestmark = pytest.mark.unittest

INJECTED = type(typing.get_args(FromDishka[object])[1])
"""The type of the mark ``FromDishka`` puts on a service a command is given."""

QUEUE_SERVICES = {
    factory.provides.type_hint
    for provider in (ProcrastinateAppProvider(), OrchestrationProvider())
    for factory in provider.factories
}
"""What a container gives only where it is given the task queue."""

WITHOUT_QUEUE = {
    "batch list",
    "batch show",
    "batch create",
    "batch lock",
    "batch reopen",
    "project list",
    "project show",
    "project migration show",
    "project migration resolve",
    "project migration revert",
    "item show",
    "mappers set-up",
    "mappers stale",
}
"""The commands, given services, that run without the task queue."""


def commands() -> Iterator[tuple[str, Callable[..., object]]]:
    """Each command given services, by its full name, and its function."""
    yield from _commands_of(create_app(), "")


def _commands_of(
    app: typer.Typer, prefix: str
) -> Iterator[tuple[str, Callable[..., object]]]:
    for command in app.registered_commands:
        assert isinstance(command, CommandInfo)
        assert command.callback is not None
        name = command.name or command.callback.__name__.replace("_", "-")
        function = getattr(command.callback, "__wrapped__", None)
        if function is not None:
            yield f"{prefix}{name}", function
    for group in app.registered_groups:
        assert group.typer_instance is not None
        yield from _commands_of(group.typer_instance, f"{prefix}{group.name} ")


def services_of(function: Callable[..., object]) -> set[object]:
    """The services a command is given."""
    return {
        typing.get_args(hint)[0]
        for hint in typing.get_type_hints(function, include_extras=True).values()
        if any(isinstance(mark, INJECTED) for mark in getattr(hint, "__metadata__", ()))
    }


def test_the_commands_without_the_task_queue_are_those_expected():
    # Act
    without_queue = {
        name
        for name, function in commands()
        if not services_of(function) & QUEUE_SERVICES
    }

    # Assert
    assert without_queue == WITHOUT_QUEUE


def test_every_command_given_services_is_found():
    # Act
    found = {name for name, _ in commands()}

    # Assert
    assert "batch search" in found
    assert "task prioritize" in found
    assert "project migration submit" in found
    assert found >= WITHOUT_QUEUE
