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

"""Pausing queues and changing the priority of the jobs waiting, against a
stored database and Procrastinate's in-memory queue."""

import asyncio
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from procrastinate import App as TaskApp
from procrastinate.testing import InMemoryConnector
from slidetap_example import ExampleSchema

from slidetap.database import DatabaseImage
from slidetap.model import BatchCreate, Dataset, ImageFormat, JobSelector, Project
from slidetap.model.errors import NotFoundError
from slidetap.orchestration import TaskControlService
from slidetap.orchestration.task_control_service import SET_PRIORITY_QUERY
from slidetap.services import DatabaseService, JobScopeService, QueuePauseService
from slidetap.task.queue_workers import QueueWorkers, paused_name

pytestmark = pytest.mark.integration


class PriorityConnector(InMemoryConnector):
    """The in-memory queue, also running the query that changes priorities."""

    def __init__(self):
        super().__init__()
        self.reverse_queries[SET_PRIORITY_QUERY] = "set_priority"

    async def set_priority_all(self, ids: list[int], priority: int) -> list[Any]:
        changed = [
            job
            for job in self.jobs.values()
            if job["id"] in ids and job["status"] == "todo"
        ]
        for job in changed:
            job["priority"] = priority
        return [{"id": job["id"]} for job in changed]


@pytest.fixture()
def task_app() -> Iterator[TaskApp]:
    """An in-memory queue with stand-ins for tasks of two queues, and one of an
    application's own queue."""
    app = TaskApp(connector=PriorityConnector())

    @app.task(name="slidetap:image", queue="image_processing", priority=-10)
    def image(image_uid: str) -> None: ...

    @app.task(name="slidetap:store", queue="image_storing", priority=-10)
    def store(batch_uid: str) -> None: ...

    @app.task(name="app:own", queue="own_queue")
    def own() -> None: ...

    with app.open():
        yield app


@pytest.fixture()
def queue_pause_service(stored_database_service: DatabaseService) -> QueuePauseService:
    return QueuePauseService(stored_database_service)


@pytest.fixture()
def control(
    task_app: TaskApp,
    queue_pause_service: QueuePauseService,
    stored_database_service: DatabaseService,
) -> TaskControlService:
    return TaskControlService(
        task_app, queue_pause_service, JobScopeService(stored_database_service)
    )


@pytest.fixture()
def batches(
    stored_database_service: DatabaseService, dataset: Dataset, project: Project
) -> tuple[UUID, UUID]:
    """Two batches of the project."""
    with stored_database_service.get_session() as session:
        stored_database_service.add_dataset(session, dataset)
        stored_database_service.add_project(session, project)
        first = stored_database_service.add_batch(
            session, BatchCreate(name="first", project_uid=project.uid)
        )
        second = stored_database_service.add_batch(
            session, BatchCreate(name="second", project_uid=project.uid)
        )
        session.commit()
        return first.uid, second.uid


def add_image(
    database_service: DatabaseService,
    schema: ExampleSchema,
    dataset: Dataset,
    batch_uid: UUID,
    identifier: str,
) -> UUID:
    with database_service.get_session() as session:
        image = DatabaseImage(
            dataset.uid,
            batch_uid,
            schema.image_schema_uid,
            identifier,
            ImageFormat.DICOM_WSI,
        )
        session.add(image)
        session.commit()
        return image.uid


def jobs(task_app: TaskApp) -> list[dict[str, Any]]:
    connector = task_app.connector
    assert isinstance(connector, InMemoryConnector)
    return list(connector.jobs.values())


def priorities(task_app: TaskApp) -> dict[str, int]:
    """The priority of each job, by its first argument's value."""
    return {
        str(next(iter(job["args"].values()))): job["priority"]
        for job in jobs(task_app)
        if job["args"]
    }


class TestPause:
    def test_paused_queue_is_paused(self, control: TaskControlService):
        # Act
        control.pause("image_processing", "network needed", "someone", None)

        # Assert
        assert [pause.queue for pause in control.get_pauses()] == ["image_processing"]
        pause = control.get_pauses()[0]
        assert pause.reason == "network needed"
        assert pause.paused_by == "someone"
        assert pause.until is None

    def test_pause_until_ends_by_itself(
        self, control: TaskControlService, queue_pause_service: QueuePauseService
    ):
        # Arrange
        control.pause(
            "image_processing", None, "someone", datetime.now(UTC) + timedelta(hours=2)
        )
        queue_pause_service.pause(
            "image_storing", None, "someone", datetime.now(UTC) - timedelta(seconds=1)
        )

        # Act
        paused = queue_pause_service.paused_queues()

        # Assert
        assert paused == {"image_processing"}
        assert [pause.queue for pause in control.get_pauses()] == ["image_processing"]

    def test_pausing_again_replaces_the_pause(self, control: TaskControlService):
        # Arrange
        control.pause("image_processing", "first", "someone", None)

        # Act
        control.pause("image_processing", "second", "someone else", None)

        # Assert
        pauses = control.get_pauses()
        assert [(pause.reason, pause.paused_by) for pause in pauses] == [
            ("second", "someone else")
        ]

    def test_pause_of_an_application_queue(self, control: TaskControlService):
        # Act
        control.pause("own_queue", None, "someone", None)

        # Assert
        assert [pause.queue for pause in control.get_pauses()] == ["own_queue"]

    def test_unknown_queue_is_refused(self, control: TaskControlService):
        # Act & Assert
        with pytest.raises(NotFoundError, match="There is no queue nothing"):
            control.pause("nothing", None, "someone", None)

    def test_end_that_has_passed_is_refused(self, control: TaskControlService):
        # Act & Assert
        with pytest.raises(ValueError, match="has passed"):
            control.pause(
                "image_processing",
                None,
                "someone",
                datetime.now(UTC) - timedelta(minutes=1),
            )

    def test_resume_ends_the_pause(self, control: TaskControlService):
        # Arrange
        control.pause("image_processing", None, "someone", None)

        # Act
        pause = control.resume("image_processing")

        # Assert
        assert pause.queue == "image_processing"
        assert control.get_pauses() == []

    def test_resuming_a_queue_not_paused_is_refused(self, control: TaskControlService):
        # Act & Assert
        with pytest.raises(NotFoundError, match="is not paused"):
            control.resume("image_processing")


class TestPrioritize:
    def test_raise_the_jobs_of_a_batch(
        self,
        task_app: TaskApp,
        control: TaskControlService,
        stored_database_service: DatabaseService,
        schema: ExampleSchema,
        dataset: Dataset,
        batches: tuple[UUID, UUID],
    ):
        # Arrange
        first = add_image(stored_database_service, schema, dataset, batches[0], "a")
        second = add_image(stored_database_service, schema, dataset, batches[1], "b")
        image = task_app.tasks["slidetap:image"]
        image.defer(image_uid=str(first))
        image.defer(image_uid=str(second))

        # Act
        change = control.prioritize(
            JobSelector(batch_uid=batches[1]), lambda job: job.priority + 5, True
        )

        # Assert
        assert (change.waiting, change.changed) == (1, 1)
        assert priorities(task_app) == {str(first): -10, str(second): -5}

    def test_dry_run_changes_nothing(
        self,
        task_app: TaskApp,
        control: TaskControlService,
        batches: tuple[UUID, UUID],
    ):
        # Arrange
        task_app.tasks["slidetap:store"].defer(batch_uid=str(batches[0]))

        # Act
        change = control.prioritize(
            JobSelector(batch_uid=batches[0]), lambda job: 20, False
        )

        # Assert
        assert (change.waiting, change.changed) == (1, 1)
        assert priorities(task_app) == {str(batches[0]): -10}

    def test_jobs_of_the_project(
        self,
        task_app: TaskApp,
        control: TaskControlService,
        batches: tuple[UUID, UUID],
        project: Project,
    ):
        # Arrange
        store = task_app.tasks["slidetap:store"]
        store.defer(batch_uid=str(batches[0]))
        store.defer(batch_uid=str(batches[1]))

        # Act
        change = control.prioritize(
            JobSelector(project_uid=project.uid), lambda job: 3, True
        )

        # Assert
        assert change.changed == 2
        assert set(priorities(task_app).values()) == {3}

    def test_job_taken_by_a_worker_is_left(
        self, task_app: TaskApp, control: TaskControlService
    ):
        # Arrange
        task_app.tasks["slidetap:store"].defer(batch_uid="taken")
        jobs(task_app)[0]["status"] = "doing"

        # Act
        change = control.prioritize(
            JobSelector(queue="image_storing"), lambda job: 3, True
        )

        # Assert
        assert (change.waiting, change.changed) == (0, 0)
        assert priorities(task_app) == {"taken": -10}

    def test_reset_gives_the_priority_of_the_task(
        self, task_app: TaskApp, control: TaskControlService
    ):
        # Arrange
        task_app.tasks["slidetap:store"].configure(priority=7).defer(batch_uid="raised")

        # Act
        change = control.prioritize(
            JobSelector(queue="image_storing"), control.task_priority, True
        )

        # Assert
        assert change.changed == 1
        assert priorities(task_app) == {"raised": -10}

    def test_reset_leaves_a_job_of_a_task_gone(
        self, task_app: TaskApp, control: TaskControlService
    ):
        # Arrange
        task_app.configure_task("slidetap:gone", queue="image_storing").defer(
            batch_uid="gone"
        )

        # Act
        change = control.prioritize(
            JobSelector(queue="image_storing"), control.task_priority, True
        )

        # Assert
        assert (change.waiting, change.changed, change.unknown_task) == (1, 0, 1)

    def test_nothing_chosen_is_refused(self, control: TaskControlService):
        # Act & Assert
        with pytest.raises(ValueError):
            control.prioritize(JobSelector(), lambda job: 3, True)

    def test_unknown_task_is_refused(self, control: TaskControlService):
        # Act & Assert
        with pytest.raises(NotFoundError, match="There is no task"):
            control.prioritize(JobSelector(task_name="nothing"), lambda job: 3, True)


class TestQueueWorkers:
    def test_queues_of_slidetap_and_of_the_application(self, task_app: TaskApp):
        # Act
        queues = QueueWorkers.queues_of(task_app)

        # Assert
        assert queues == [
            "builtin",
            "default",
            "image_processing",
            "image_storing",
            "metadata_import",
            "own_queue",
        ]

    def test_each_queue_has_its_concurrency(self, task_app: TaskApp):
        # Act
        workers = QueueWorkers(
            task_app,
            concurrency_of=lambda queue: 4 if queue == "image_processing" else 1,
            paused_queues=set,
            poll_interval=1,
        )

        # Assert
        assert workers.workers["image_processing"].concurrency == 4
        assert workers.workers["image_storing"].concurrency == 1
        assert workers.workers["image_storing"].queues == ["image_storing"]

    def test_paused_queue_takes_no_new_jobs_and_resumes(self, task_app: TaskApp):
        # Arrange
        ran: list[str] = []
        started = threading.Event()
        finish = threading.Event()

        @task_app.task(name="test:long", queue="image_processing")
        def long(name: str) -> None:
            ran.append(name)
            started.set()
            finish.wait(5)

        @task_app.task(name="test:short", queue="image_processing")
        def short(name: str) -> None:
            ran.append(name)

        @task_app.task(name="test:other", queue="image_storing")
        def other(name: str) -> None:
            ran.append(name)

        paused: set[str] = set()
        workers = QueueWorkers(
            task_app,
            concurrency_of=lambda queue: 2,
            paused_queues=lambda: set(paused),
            poll_interval=0.02,
            worker_options={"fetch_job_polling_interval": 0.02, "listen_notify": False},
        )

        async def scenario() -> None:
            stop = asyncio.Event()
            running = asyncio.create_task(workers.run_until(stop))
            await long.defer_async(name="long")
            await asyncio.to_thread(started.wait, 5)

            paused.add("image_processing")
            await until(
                lambda: (
                    workers.workers["image_processing"].queues
                    == [paused_name("image_processing")]
                )
            )
            await short.defer_async(name="short while paused")
            await other.defer_async(name="other queue")
            await until(lambda: "other queue" in ran)
            await asyncio.sleep(0.1)
            assert "short while paused" not in ran

            finish.set()
            await until(lambda: job_status(task_app, "test:long") == "succeeded")

            paused.clear()
            await until(lambda: "short while paused" in ran)
            stop.set()
            await running

        # Act
        asyncio.run(asyncio.wait_for(scenario(), 10))

        # Assert
        assert ran == ["long", "other queue", "short while paused"]


def test_every_slot_runs_a_job_at_once_with_the_pauses_still_read(
    task_app: TaskApp,
):
    """With more slots than Python's default thread pool has threads, at most
    32, every slot runs a job at once, and the pauses are read while they do."""
    # Arrange
    slots = 40
    together = threading.Barrier(slots, timeout=5)
    finish = threading.Event()
    running_together: list[int] = []
    reads: list[set[str]] = []

    @task_app.task(name="test:together", queue="image_processing")
    def run_together(number: int) -> None:
        together.wait()
        running_together.append(number)
        finish.wait(5)

    def paused_queues() -> set[str]:
        reads.append(set())
        return set()

    workers = QueueWorkers(
        task_app,
        concurrency_of=lambda queue: slots if queue == "image_processing" else 1,
        paused_queues=paused_queues,
        poll_interval=0.02,
        worker_options={"fetch_job_polling_interval": 0.02, "listen_notify": False},
    )

    async def scenario() -> tuple[int, int]:
        for number in range(slots):
            await run_together.defer_async(number=number)
        stop = asyncio.Event()
        running = asyncio.create_task(workers.run_until(stop))
        try:
            await until(lambda: len(running_together) == slots)
            reads_when_full = len(reads)
            await until(lambda: len(reads) > reads_when_full)
            return len(running_together), len(reads) - reads_when_full
        finally:
            finish.set()
            stop.set()
            await running

    # Act
    ran_together, reads_while_full = asyncio.run(asyncio.wait_for(scenario(), 10))

    # Assert
    assert ran_together == slots
    assert reads_while_full > 0


def test_queue_paused_at_start_takes_no_job(task_app: TaskApp):
    # Arrange
    ran: list[str] = []

    @task_app.task(name="test:image", queue="image_processing")
    def image(name: str) -> None:
        ran.append(name)

    paused = {"image_processing"}
    workers = QueueWorkers(
        task_app,
        concurrency_of=lambda queue: 2,
        paused_queues=lambda: set(paused),
        poll_interval=0.02,
        worker_options={"fetch_job_polling_interval": 0.02, "listen_notify": False},
    )

    async def scenario() -> list[str]:
        await image.defer_async(name="waiting")
        stop = asyncio.Event()
        running = asyncio.create_task(workers.run_until(stop))
        await asyncio.sleep(0.5)
        ran_while_paused = list(ran)
        paused.clear()
        await until(lambda: "waiting" in ran)
        stop.set()
        await running
        return ran_while_paused

    # Act
    ran_while_paused = asyncio.run(asyncio.wait_for(scenario(), 10))

    # Assert
    assert ran_while_paused == []
    assert ran == ["waiting"]


async def until(condition: Any, timeout: float = 5) -> None:
    """Wait until the condition holds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("The condition did not come to hold.")
        await asyncio.sleep(0.01)


def job_status(task_app: TaskApp, task_name: str) -> str | None:
    return next(
        (job["status"] for job in jobs(task_app) if job["task_name"] == task_name),
        None,
    )
