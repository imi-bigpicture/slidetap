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

"""``slidetap task``: what the background queue holds, for looking at.

These open the task queue, so the application's ``create_container()`` must
take further providers.
"""

from typing import Annotated

import typer

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.output import Json, print_heading, print_json, print_table
from slidetap.migrations.cli import DbUri
from slidetap.model import TaskCounts, TaskJob, TaskJobStatus
from slidetap.orchestration import TaskQueueService
from slidetap.orchestration.task_queue_service import DEFAULT_JOB_LIMIT, MAX_JOB_LIMIT

app = typer.Typer(help="Look at the background queue.", no_args_is_help=True)

COUNT_HEADERS = ("name", "todo", "doing", "failed", "succeeded", "cancelled", "aborted")


def count_rows(counts: list[TaskCounts]) -> list[tuple[object, ...]]:
    """The counts as rows under :data:`COUNT_HEADERS`."""
    return [
        (
            count.name,
            count.todo,
            count.doing,
            count.failed,
            count.succeeded,
            count.cancelled,
            count.aborted,
        )
        for count in counts
    ]


def summarize(task_queue_service: TaskQueueService, json: bool) -> None:
    """Print how many jobs of each queue and of each task are in each status."""
    queues = task_queue_service.get_queue_counts()
    tasks = task_queue_service.get_task_counts()
    if json:
        print_json({"queues": queues, "tasks": tasks})
        return
    typer.echo("Queues:")
    print_table(COUNT_HEADERS, count_rows(queues))
    print_heading("Tasks")
    print_table(COUNT_HEADERS, count_rows(tasks))


def list_jobs(
    task_queue_service: TaskQueueService,
    status: TaskJobStatus | None,
    task: str | None,
    queue: str | None,
    limit: int,
    json: bool,
) -> None:
    """Print the newest jobs, filtered by what is given."""
    jobs = task_queue_service.get_jobs(
        status=status, task=task, queue=queue, limit=limit
    )
    if json:
        print_json(jobs)
        return
    print_table(
        (
            "id",
            "task",
            "queue",
            "status",
            "priority",
            "attempts",
            "deferred",
            "started",
            "finished",
            "arguments",
        ),
        [job_row(job) for job in jobs],
    )


def job_row(job: TaskJob) -> tuple[object, ...]:
    """A job as a row of the listing, the task by the last part of its name."""
    return (
        job.id,
        job.task_name.rsplit(".", 1)[-1],
        job.queue,
        job.status.value,
        job.priority,
        job.attempts,
        job.deferred_at,
        job.started_at,
        job.finished_at,
        " ".join(f"{name}={value}" for name, value in job.args.items()),
    )


StatusOption = Annotated[
    TaskJobStatus | None,
    typer.Option(
        "--status",
        help="Only jobs in this status. Every status but succeeded if not given.",
    ),
]
TaskOption = Annotated[
    str | None, typer.Option("--task", help="Only jobs of this task, by its full name.")
]
QueueOption = Annotated[
    str | None, typer.Option("--queue", help="Only jobs in this queue.")
]
LimitOption = Annotated[
    int,
    typer.Option(
        "--limit",
        min=1,
        max=MAX_JOB_LIMIT,
        help="How many of the newest jobs to list.",
    ),
]


@app.command("summary")
def summary_command(db_uri: DbUri = "", json: Json = False) -> None:
    """Count the jobs of each queue and of each task, by status."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        summarize(container.get(TaskQueueService), json)


@app.command("list")
def list_command(
    status: StatusOption = None,
    task: TaskOption = None,
    queue: QueueOption = None,
    limit: LimitOption = DEFAULT_JOB_LIMIT,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """List the newest jobs, newest first."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        list_jobs(container.get(TaskQueueService), status, task, queue, limit, json)
