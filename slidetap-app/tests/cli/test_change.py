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

from contextlib import nullcontext
from pathlib import Path

import pytest
from decoy import Decoy
from dishka import Container
from sqlalchemy.orm import Session

from slidetap.cli import change as change_module
from slidetap.cli.change import change
from slidetap.cli.errors import CliError
from slidetap.services import DatabaseService, MapperService

pytestmark = pytest.mark.unittest


class RecordedSnapshots:
    """Stands in for the snapshots of a database, recording those taken."""

    taken: list[str] = []

    def __init__(self, db_uri: str, folder: Path):
        self.db_uri = db_uri

    @classmethod
    def folder_from_environment(cls) -> Path:
        return Path("snapshots")

    def create(self, label: str):
        RecordedSnapshots.taken.append(label)
        return type("Snapshot", (), {"name": f"20261212-{label}"})()


class UnconfiguredSnapshots(RecordedSnapshots):
    @classmethod
    def folder_from_environment(cls) -> Path:
        raise ValueError("No folder for the snapshots.")


@pytest.fixture
def snapshots(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    RecordedSnapshots.taken = []
    monkeypatch.setattr(change_module, "DatabaseSnapshots", RecordedSnapshots)
    monkeypatch.setenv("SLIDETAP_DBURI", "postgresql://the/database")
    return RecordedSnapshots.taken


@pytest.fixture
def session(decoy: Decoy) -> Session:
    return decoy.mock(cls=Session)


@pytest.fixture
def container(decoy: Decoy, session: Session) -> Container:
    container = decoy.mock(cls=Container)
    database_service = decoy.mock(cls=DatabaseService)
    decoy.when(container.get(DatabaseService)).then_return(database_service)
    decoy.when(database_service.get_session(commit=False)).then_return(
        nullcontext(session)  # type: ignore[arg-type]
    )
    return container


class TestChange:
    def test_a_dry_run_is_rolled_back_without_a_snapshot(
        self,
        decoy: Decoy,
        container: Container,
        session: Session,
        snapshots: list[str],
    ):
        # Act
        with change(container, "remap", apply=False) as run:
            assert run.session is session
            assert not run.apply

        # Assert
        decoy.verify(session.rollback(), times=1)
        decoy.verify(session.commit(), times=0)
        assert snapshots == []

    def test_an_applied_change_is_committed_after_a_snapshot(
        self,
        decoy: Decoy,
        container: Container,
        session: Session,
        snapshots: list[str],
    ):
        # Act
        with change(container, "remap", apply=True) as run:
            assert run.apply

        # Assert
        decoy.verify(session.commit(), times=1)
        decoy.verify(session.rollback(), times=0)
        assert snapshots == ["before-remap"]

    def test_an_applied_change_can_skip_the_snapshot(
        self,
        decoy: Decoy,
        container: Container,
        session: Session,
        snapshots: list[str],
    ):
        # Act
        with change(container, "remap", apply=True, snapshot=False):
            pass

        # Assert
        decoy.verify(session.commit(), times=1)
        assert snapshots == []

    def test_a_failed_change_is_not_committed(
        self,
        decoy: Decoy,
        container: Container,
        session: Session,
        snapshots: list[str],
    ):
        # Act
        with (
            pytest.raises(RuntimeError),
            change(container, "remap", apply=True),
        ):
            raise RuntimeError("The change failed.")

        # Assert
        decoy.verify(session.commit(), times=0)

    def test_without_a_snapshot_folder_the_change_is_refused_before_it_runs(
        self,
        decoy: Decoy,
        container: Container,
        session: Session,
        monkeypatch: pytest.MonkeyPatch,
    ):
        # Arrange
        monkeypatch.setattr(change_module, "DatabaseSnapshots", UnconfiguredSnapshots)
        monkeypatch.setenv("SLIDETAP_DBURI", "postgresql://the/database")
        ran = False

        # Act
        with (
            pytest.raises(CliError, match="--no-snapshot"),
            change(container, "remap", apply=True),
        ):
            ran = True

        # Assert
        assert not ran
        decoy.verify(session.commit(), times=0)

    def test_the_services_are_those_of_the_application(
        self, decoy: Decoy, container: Container, snapshots: list[str]
    ):
        # Arrange
        mapper_service = decoy.mock(cls=MapperService)
        decoy.when(container.get(MapperService)).then_return(mapper_service)

        # Act
        with change(container, "remap", apply=False) as run:
            # Assert
            assert run.get(MapperService) is mapper_service
