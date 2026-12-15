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

"""The commands that pause queues and change the priority of the jobs waiting,
with the control service a decoy."""

import datetime
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import pytest
from decoy import Decoy, matchers
from dishka import Container
from procrastinate import App as TaskApp
from procrastinate.testing import InMemoryConnector

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import main
from slidetap.cli.task import parse_duration, parse_until
from slidetap.model import JobSelector, PriorityChange, QueuePause
from slidetap.model.errors import NotFoundError
from slidetap.orchestration import TaskControlService

pytestmark = pytest.mark.unittest


@pytest.fixture
def control(decoy: Decoy) -> TaskControlService:
    return decoy.mock(cls=TaskControlService)


@pytest.fixture
def opened(
    decoy: Decoy, control: TaskControlService, monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    """The application's container, giving the control service and a queue
    with one task. Records whether each command opened it with the queue."""
    task_app = TaskApp(connector=InMemoryConnector())

    @task_app.task(name="slidetap:post_process_image")
    def post_process_image(image_uid: str) -> None: ...

    container = decoy.mock(cls=Container)
    decoy.when(container.get(TaskApp)).then_return(task_app)
    decoy.when(container.get(TaskControlService)).then_return(control)
    opened: list[bool] = []

    @contextmanager
    def open_container(
        db_uri: str = "", with_queue: bool = False
    ) -> Iterator[Container]:
        opened.append(with_queue)
        yield container

    monkeypatch.setattr(ApplicationContainer, "open", open_container)
    return opened


def run(capsys: pytest.CaptureFixture[str], *arguments: str) -> tuple[int, str, str]:
    exit_code = main(list(arguments))
    captured = capsys.readouterr()
    return exit_code, captured.out, captured.err


def pause_of(
    queue: str, until: datetime.datetime | None = None, reason: str | None = None
) -> QueuePause:
    return QueuePause(
        queue=queue,
        reason=reason,
        paused_by="someone",
        paused_at=datetime.datetime(2026, 12, 15, 8, tzinfo=datetime.UTC),
        until=until,
    )


class TestPause:
    def test_pause_until_resumed(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            control.pause("image_processing", "network", matchers.Anything(), None)
        ).then_return(pause_of("image_processing"))

        # Act
        exit_code, out, _ = run(
            capsys, "task", "pause", "image_processing", "--reason", "network"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert "Paused queue image_processing until it is resumed." in out
        assert opened == [True]

    def test_pause_for_a_while(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        ends: list[datetime.datetime] = []
        end = datetime.datetime(2026, 12, 15, 10, tzinfo=datetime.UTC)

        def pause(
            queue: str, reason: str | None, by: str, until: datetime.datetime | None
        ) -> QueuePause:
            assert until is not None
            ends.append(until)
            return pause_of(queue, end)

        decoy.when(
            control.pause(
                "image_storing", None, matchers.Anything(), matchers.Anything()
            )
        ).then_do(pause)
        before = datetime.datetime.now(datetime.UTC)

        # Act
        exit_code, out, _ = run(capsys, "task", "pause", "image_storing", "--for", "2h")

        # Assert
        assert exit_code == ExitCode.OK
        assert before + datetime.timedelta(hours=2) <= ends[0]
        assert ends[0] <= datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            hours=2
        )
        assert f"until {end.astimezone().strftime('%Y-%m-%d %H:%M')}" in out

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--for", "2h", "--until", "18:00"],
            ["--for", "two hours"],
            ["--until", "evening"],
        ],
    )
    def test_usage_errors(
        self,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
        arguments: list[str],
    ):
        # Act
        exit_code, _, err = run(capsys, "task", "pause", "image_processing", *arguments)

        # Assert
        assert exit_code == ExitCode.USAGE
        assert err

    def test_unknown_queue_fails(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(
            control.pause("nothing", None, matchers.Anything(), None)
        ).then_raise(NotFoundError("There is no queue nothing."))

        # Act
        exit_code, _, err = run(capsys, "task", "pause", "nothing")

        # Assert
        assert exit_code == ExitCode.FAILED
        assert "There is no queue nothing." in err

    def test_resume(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(control.resume("image_processing")).then_return(
            pause_of("image_processing")
        )

        # Act
        exit_code, out, _ = run(capsys, "task", "resume", "image_processing")

        # Assert
        assert exit_code == ExitCode.OK
        assert "Resumed queue image_processing" in out

    def test_pauses_listed(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(control.get_pauses()).then_return(
            [pause_of("image_processing", reason="network")]
        )

        # Act
        exit_code, out, _ = run(capsys, "task", "pauses")

        # Assert
        assert exit_code == ExitCode.OK
        assert "image_processing" in out
        assert "network" in out
        assert "when resumed" in out

    def test_no_pauses(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        decoy.when(control.get_pauses()).then_return([])

        # Act
        _, out, _ = run(capsys, "task", "pauses")

        # Assert
        assert "No queue is paused." in out


class TestPrioritize:
    def test_dry_run_counts_and_says_so(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        batch_uid = uuid4()
        selector = JobSelector(batch_uid=batch_uid)
        decoy.when(
            control.prioritize(selector, matchers.Anything(), False)
        ).then_return(PriorityChange(selector=selector, waiting=4, changed=3))

        # Act
        exit_code, out, _ = run(
            capsys, "task", "prioritize", "--batch", str(batch_uid), "--raise"
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert (
            f"Would raise the priority by 5 of 3 of the 4 job(s) waiting of batch "
            f"{batch_uid}. Nothing was changed" in out
        )

    def test_apply_with_the_task_by_its_short_name(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        selector = JobSelector(task_name="slidetap:post_process_image")
        decoy.when(control.prioritize(selector, matchers.Anything(), True)).then_return(
            PriorityChange(selector=selector, waiting=2, changed=2, unknown_task=1)
        )

        # Act
        exit_code, out, _ = run(
            capsys,
            "task",
            "prioritize",
            "--task",
            "post_process_image",
            "--to",
            "8",
            "--apply",
        )

        # Assert
        assert exit_code == ExitCode.OK
        assert (
            "Changed 2 of the 2 job(s) waiting of task slidetap:post_process_image: "
            "set the priority to 8." in out
        )
        assert "Jobs queued later have the priority of their task." in out
        assert "1 job(s) of a task the application does not have" in out

    def test_raise_and_lower_move_by_the_step(
        self,
        decoy: Decoy,
        control: TaskControlService,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
    ):
        # Arrange
        given: list[int | None] = []
        job = type("JobStub", (), {"priority": -10})()

        def prioritize(selector, priority_of, apply) -> PriorityChange:
            given.append(priority_of(job))
            return PriorityChange(selector=selector, waiting=1, changed=1)

        decoy.when(
            control.prioritize(
                matchers.Anything(), matchers.Anything(), matchers.Anything()
            )
        ).then_do(prioritize)

        # Act
        run(capsys, "task", "prioritize", "--queue", "image_processing", "--raise")
        run(capsys, "task", "prioritize", "--queue", "image_processing", "--lower")

        # Assert
        assert given == [-5, -15]

    @pytest.mark.parametrize(
        "arguments",
        [
            ["--raise"],
            ["--queue", "image_processing"],
            ["--queue", "image_processing", "--raise", "--reset"],
            ["--task", "nothing", "--raise"],
        ],
    )
    def test_usage_errors(
        self,
        opened: list[bool],
        capsys: pytest.CaptureFixture[str],
        arguments: list[str],
    ):
        # Act
        exit_code, _, err = run(capsys, "task", "prioritize", *arguments)

        # Assert
        assert exit_code == ExitCode.USAGE
        assert err


class TestTimes:
    @pytest.mark.parametrize(
        ("text", "duration"),
        [
            ("30m", datetime.timedelta(minutes=30)),
            ("2h", datetime.timedelta(hours=2)),
            ("1h30m", datetime.timedelta(hours=1, minutes=30)),
            ("1d", datetime.timedelta(days=1)),
        ],
    )
    def test_duration(self, text: str, duration: datetime.timedelta):
        assert parse_duration(text) == duration

    def test_time_of_day_still_to_come_is_today(self):
        # Arrange
        now = datetime.datetime(2026, 12, 15, 9, tzinfo=datetime.UTC)

        # Act
        until = parse_until("18:00", now)

        # Assert
        assert until == datetime.datetime(2026, 12, 15, 18, tzinfo=datetime.UTC)

    def test_time_of_day_passed_is_tomorrow(self):
        # Arrange
        now = datetime.datetime(2026, 12, 15, 19, tzinfo=datetime.UTC)

        # Act
        until = parse_until("18:00", now)

        # Assert
        assert until == datetime.datetime(2026, 12, 16, 18, tzinfo=datetime.UTC)

    def test_date_and_time(self):
        # Act
        until = parse_until("2026-12-24T08:00", datetime.datetime.now(datetime.UTC))

        # Assert
        assert until == datetime.datetime(2026, 12, 24, 8).astimezone()
