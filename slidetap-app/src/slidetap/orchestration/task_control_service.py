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

"""Pausing queues of the background queue, and changing the priority of the
jobs waiting in it."""

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime

from procrastinate import App as TaskApp
from procrastinate.jobs import Job

from slidetap.model import JobSelector, PriorityChange, QueuePause
from slidetap.model.errors import NotFoundError
from slidetap.services import JobScopeService, QueuePauseService
from slidetap.task.queue_workers import QueueWorkers

SET_PRIORITY_QUERY = """
UPDATE procrastinate_jobs SET priority = %(priority)s
WHERE id = ANY(%(ids)s) AND status = 'todo'
RETURNING id
"""
"""Give jobs still waiting another priority. A job a worker has taken since it
was listed is left as it is."""


class TaskControlService:
    """Pauses and resumes the queues, and changes the priority of the jobs
    waiting.

    A queue is paused by its workers taking no new jobs, read by the worker
    process from :class:`~slidetap.services.QueuePauseService`. A priority is
    changed in the queue itself, which a worker reads each time it takes a job,
    so the jobs keep their place, attempts and locks.
    """

    def __init__(
        self,
        task_app: TaskApp,
        queue_pause_service: QueuePauseService,
        job_scope_service: JobScopeService,
    ):
        self._task_app = task_app
        self._queue_pause_service = queue_pause_service
        self._job_scope_service = job_scope_service

    @property
    def queues(self) -> list[str]:
        """The queues there are."""
        return QueueWorkers.queues_of(self._task_app)

    def get_pauses(self) -> list[QueuePause]:
        """The queues paused, oldest pause first."""
        return self._queue_pause_service.get_pauses()

    def pause(
        self,
        queue: str,
        reason: str | None,
        paused_by: str,
        until: datetime | None,
    ) -> QueuePause:
        """Pause a queue until the time given, or until it is resumed.

        Raises
        ------
        NotFoundError
            If there is no such queue.
        ValueError
            If the time given has passed.
        """
        self._assert_queue(queue)
        if until is not None and until <= datetime.now(UTC):
            raise ValueError(f"The pause would end at {until}, which has passed.")
        return self._queue_pause_service.pause(queue, reason, paused_by, until)

    def resume(self, queue: str) -> QueuePause:
        """End the pause of a queue, giving the pause.

        Raises
        ------
        NotFoundError
            If there is no such queue, or it is not paused.
        """
        self._assert_queue(queue)
        pause = self._queue_pause_service.resume(queue)
        if pause is None:
            raise NotFoundError(f"Queue {queue} is not paused.")
        return pause

    def prioritize(
        self,
        selector: JobSelector,
        priority_of: Callable[[Job], int | None],
        apply: bool,
    ) -> PriorityChange:
        """Give the jobs waiting that the selector chooses the priority that
        ``priority_of`` gives each, or count them.

        A job for which ``priority_of`` gives nothing is left as it is, counted
        as of an unknown task.

        Raises
        ------
        ValueError
            If the selector chooses nothing.
        NotFoundError
            If the selector names a queue or task there is not.
        """
        if selector.is_empty:
            raise ValueError("Choose the jobs by queue, task, project or batch.")
        if selector.queue is not None:
            self._assert_queue(selector.queue)
        if (
            selector.task_name is not None
            and selector.task_name not in self._task_app.tasks
        ):
            raise NotFoundError(f"There is no task {selector.task_name}.")
        waiting = self._waiting(selector)
        by_priority: dict[int, list[int]] = defaultdict(list)
        unknown_task = 0
        for job in waiting:
            priority = priority_of(job)
            if priority is None:
                unknown_task += 1
            elif priority != job.priority and job.id is not None:
                by_priority[priority].append(job.id)
        changed = sum(len(ids) for ids in by_priority.values())
        if apply:
            changed = sum(
                self._set_priority(ids, priority)
                for priority, ids in by_priority.items()
            )
        return PriorityChange(
            selector=selector,
            waiting=len(waiting),
            changed=changed,
            unknown_task=unknown_task,
        )

    def task_priority(self, job: Job) -> int | None:
        """The priority of the job's task, or nothing for a task the
        application does not have."""
        task = self._task_app.tasks.get(job.task_name)
        return None if task is None else task.priority

    def _waiting(self, selector: JobSelector) -> list[Job]:
        """The jobs waiting that the selector chooses."""
        jobs = list(
            self._task_app.job_manager.list_jobs(
                status="todo", queue=selector.queue, task=selector.task_name
            )
        )
        if not selector.needs_scope:
            return jobs
        scopes = self._job_scope_service.get_scopes([job.task_kwargs for job in jobs])
        return [
            job
            for job, scope in zip(jobs, scopes, strict=True)
            if selector.matches_scope(scope)
        ]

    def _set_priority(self, ids: list[int], priority: int) -> int:
        """Give the jobs still waiting the priority, giving how many were."""
        rows = self._task_app.connector.get_sync_connector().execute_query_all(
            SET_PRIORITY_QUERY, ids=ids, priority=priority
        )
        return len(rows)

    def _assert_queue(self, queue: str) -> None:
        if queue not in self.queues:
            raise NotFoundError(
                f"There is no queue {queue}. The queues are {', '.join(self.queues)}."
            )
