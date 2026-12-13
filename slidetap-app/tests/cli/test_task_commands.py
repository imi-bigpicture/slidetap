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

"""``slidetap task``, with the queue service a decoy: the test database has no
queue of its own."""

import datetime
import json
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from decoy import Decoy
from dishka import Container

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import ExitCode
from slidetap.cli.main import main
from slidetap.model import TaskCounts, TaskJob, TaskJobStatus
from slidetap.orchestration import TaskQueueService

pytestmark = pytest.mark.unittest


def counts(name: str, todo: int = 0, failed: int = 0) -> TaskCounts:
    return TaskCounts(
        name=name,
        jobs_count=todo + failed,
        todo=todo,
        doing=0,
        succeeded=0,
        failed=failed,
        cancelled=0,
        aborted=0,
    )


@pytest.fixture
def task_queue_service(decoy: Decoy) -> TaskQueueService:
    return decoy.mock(cls=TaskQueueService)


@pytest.fixture
def opened_with_queue(
    decoy: Decoy, task_queue_service: TaskQueueService, monkeypatch: pytest.MonkeyPatch
) -> list[bool]:
    """The application's container, a decoy giving the queue service. Records
    whether each command opened it with the queue."""
    container = decoy.mock(cls=Container)
    decoy.when(container.get(TaskQueueService)).then_return(task_queue_service)
    opened: list[bool] = []

    @contextmanager
    def open_container(
        db_uri: str = "", with_queue: bool = False
    ) -> Iterator[Container]:
        opened.append(with_queue)
        yield container

    monkeypatch.setattr(ApplicationContainer, "open", open_container)
    return opened


def test_summary_counts_queues_and_tasks(
    decoy: Decoy,
    task_queue_service: TaskQueueService,
    opened_with_queue: list[bool],
    capsys: pytest.CaptureFixture[str],
):
    # Arrange
    decoy.when(task_queue_service.get_queue_counts()).then_return(
        [counts("image_processing", todo=3)]
    )
    decoy.when(task_queue_service.get_task_counts()).then_return(
        [counts("slidetap.task.tasks.post_process_image", todo=2, failed=1)]
    )

    # Act
    exit_code = main(["task", "summary"])

    # Assert
    assert exit_code == ExitCode.OK
    assert opened_with_queue == [True]
    assert capsys.readouterr().out.splitlines() == [
        "Queues:",
        "name              todo  doing  failed  succeeded  cancelled  aborted",
        "image_processing  3     0      0       0          0          0",
        "",
        "Tasks:",
        "name                                    todo  doing  failed  succeeded"
        "  cancelled  aborted",
        "slidetap.task.tasks.post_process_image  2     0      1       0"
        "          0          0",
    ]


def test_list_passes_the_filters_and_gives_json(
    decoy: Decoy,
    task_queue_service: TaskQueueService,
    opened_with_queue: list[bool],
    capsys: pytest.CaptureFixture[str],
):
    # Arrange
    job = TaskJob(
        id=7,
        task_name="slidetap.task.tasks.store_image",
        queue="image_processing",
        status=TaskJobStatus.FAILED,
        priority=0,
        attempts=2,
        scheduled_at=None,
        lock=None,
        worker_id=None,
        abort_requested=False,
        deferred_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        args={"image_uid": "abc"},
    )
    decoy.when(
        task_queue_service.get_jobs(
            status=TaskJobStatus.FAILED,
            task=None,
            queue="image_processing",
            limit=5,
        )
    ).then_return([job])

    # Act
    exit_code = main(
        [
            "task",
            "list",
            "--status",
            "failed",
            "--queue",
            "image_processing",
            "--limit",
            "5",
            "--json",
        ]
    )

    # Assert
    assert exit_code == ExitCode.OK
    assert opened_with_queue == [True]
    listed = json.loads(capsys.readouterr().out)
    assert [(job["id"], job["taskName"], job["args"]) for job in listed] == [
        (7, "slidetap.task.tasks.store_image", {"image_uid": "abc"})
    ]


def test_list_shows_a_job_by_its_task_and_arguments(
    decoy: Decoy,
    task_queue_service: TaskQueueService,
    opened_with_queue: list[bool],
    capsys: pytest.CaptureFixture[str],
):
    # Arrange
    job = TaskJob(
        id=7,
        task_name="slidetap.task.tasks.store_image",
        queue="image_processing",
        status=TaskJobStatus.TODO,
        priority=10,
        attempts=0,
        scheduled_at=None,
        lock=None,
        worker_id=None,
        abort_requested=False,
        args={"image_uid": "abc", "batch_uid": "def"},
    )
    decoy.when(
        task_queue_service.get_jobs(status=None, task=None, queue=None, limit=200)
    ).then_return([job])

    # Act
    exit_code = main(["task", "list"])

    # Assert
    assert exit_code == ExitCode.OK
    row = capsys.readouterr().out.splitlines()[1].split()
    assert row == [
        "7",
        "store_image",
        "image_processing",
        "todo",
        "10",
        "0",
        "-",
        "-",
        "-",
        "image_uid=abc",
        "batch_uid=def",
    ]


def test_list_refuses_a_limit_over_the_most(opened_with_queue: list[bool]):
    # Act
    exit_code = main(["task", "list", "--limit", "100000"])

    # Assert
    assert exit_code == ExitCode.USAGE
    assert opened_with_queue == []
