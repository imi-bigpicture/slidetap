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

from importlib.metadata import EntryPoint

import pytest

from slidetap.cli import main as main_module
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import ENTRY_POINT_GROUP, main

pytestmark = pytest.mark.unittest


def install(monkeypatch: pytest.MonkeyPatch, **groups: str) -> None:
    """Have the given command groups installed, as name and entry point value."""
    installed = [
        EntryPoint(name, value, ENTRY_POINT_GROUP) for name, value in groups.items()
    ]
    monkeypatch.setattr(
        main_module,
        "entry_points",
        lambda group: installed if group == ENTRY_POINT_GROUP else [],
    )


@pytest.fixture(autouse=True)
def nothing_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)


class TestMain:
    def test_the_groups_of_slidetap_are_listed(
        self, capsys: pytest.CaptureFixture[str]
    ):
        # Act
        exit_code = main(["--help"])

        # Assert
        assert exit_code == ExitCode.OK
        output = capsys.readouterr().out
        for group in ("db", "mappers", "project", "batch", "item", "task"):
            assert group in output

    def test_a_group_of_slidetap_runs(self, capsys: pytest.CaptureFixture[str]):
        # Act
        exit_code = main(["db", "snapshot", "--help"])

        # Assert
        assert exit_code == ExitCode.OK
        assert "restore" in capsys.readouterr().out

    def test_a_group_of_an_application_is_added(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        # Arrange
        install(monkeypatch, skin="tests.cli.plugin:app")

        # Act
        exit_code = main(["skin", "hello"])

        # Assert
        assert exit_code == ExitCode.OK
        assert "Hello from the application." in capsys.readouterr().out

    @pytest.mark.parametrize(
        ["name", "value", "reason"],
        [
            ["broken", "tests.cli.no_such_module:app", "ModuleNotFoundError"],
            ["db", "tests.cli.plugin:app", "the name is taken"],
            ["task", "tests.cli.plugin:app", "the name is taken"],
            ["other", "tests.cli.plugin:not_a_group", "is no typer.Typer"],
        ],
    )
    def test_a_group_that_cannot_be_added_is_left_out_with_a_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        name: str,
        value: str,
        reason: str,
    ):
        # Arrange
        install(monkeypatch, **{name: value, "skin": "tests.cli.plugin:app"})

        # Act
        exit_code = main(["skin", "hello"])

        # Assert
        assert exit_code == ExitCode.OK
        captured = capsys.readouterr()
        assert f"Left out the command group {name}" in captured.err
        assert reason in captured.err
        assert "Hello from the application." in captured.out

    def test_a_command_that_cannot_run_says_why_and_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        # Arrange
        install(monkeypatch, skin="tests.cli.plugin:app")

        # Act
        exit_code = main(["skin", "fail"])

        # Assert
        assert exit_code == ExitCode.FAILED
        assert "Error: Nothing to work on." in capsys.readouterr().err

    def test_a_refusal_has_its_own_exit_code(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        # Arrange
        install(monkeypatch, skin="tests.cli.plugin:app")

        # Act
        exit_code = main(["skin", "refuse"])

        # Assert
        assert exit_code == ExitCode.REFUSED
        assert "Refused: The batch is being stored." in capsys.readouterr().err

    def test_an_unknown_command_is_a_usage_error(
        self, capsys: pytest.CaptureFixture[str]
    ):
        # Act
        exit_code = main(["no-such-group"])

        # Assert
        assert exit_code == ExitCode.USAGE
        assert "No such command" in capsys.readouterr().err
