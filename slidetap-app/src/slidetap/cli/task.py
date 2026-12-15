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

"""``slidetap task``: what the background queue holds, pausing its queues, and
changing the priority of the work waiting in it.

These open the task queue, so the application's ``create_container()`` must
take further providers.
"""

import getpass
import re
from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Annotated
from uuid import UUID

import typer
from procrastinate import App as TaskApp
from procrastinate.jobs import Job

from slidetap.cli.context import ApplicationContainer
from slidetap.cli.errors import CliError, ExitCode
from slidetap.cli.output import Json, print_heading, print_json, print_table
from slidetap.migrations.cli import DbUri
from slidetap.model import (
    JobSelector,
    QueuePause,
    TaskCounts,
    TaskJob,
    TaskJobStatus,
)
from slidetap.orchestration import TaskControlService, TaskQueueService
from slidetap.orchestration.task_queue_service import DEFAULT_JOB_LIMIT, MAX_JOB_LIMIT

app = typer.Typer(
    help="Look at the background queue, pause its queues and change the priority "
    "of the work waiting.",
    no_args_is_help=True,
)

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


QueueArgument = Annotated[
    str, typer.Argument(help="The queue, as `task summary` names it.")
]
ForOption = Annotated[
    str | None,
    typer.Option(
        "--for",
        help="End the pause after this long, such as 30m, 2h or 1h30m. "
        "Without it or --until the pause lasts until the queue is resumed.",
    ),
]
UntilOption = Annotated[
    str | None,
    typer.Option(
        "--until",
        help="End the pause at this local time: a time of day such as 18:00, "
        "the next time it comes, or a date and time such as 2026-12-24T08:00.",
    ),
]
ReasonOption = Annotated[
    str | None, typer.Option("--reason", help="Why, for whoever reads the pauses.")
]

DURATION_PART = re.compile(r"(\d+)([smhd])")
DURATION_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_duration(text: str) -> timedelta:
    """A duration such as 30m, 2h or 1h30m."""
    parts = DURATION_PART.findall(text)
    if not parts or "".join(amount + unit for amount, unit in parts) != text:
        raise CliError(
            f"{text} is not a duration such as 30m, 2h or 1h30m.", ExitCode.USAGE
        )
    duration = timedelta()
    for amount, unit in parts:
        duration += timedelta(**{DURATION_UNITS[unit]: int(amount)})
    return duration


def parse_until(text: str, now: datetime) -> datetime:
    """A local time of day, the next time it comes, or a local date and time."""
    try:
        time_of_day = time.fromisoformat(text)
    except ValueError:
        time_of_day = None
    if time_of_day is not None:
        until = datetime.combine(now.date(), time_of_day, tzinfo=now.tzinfo)
        return until if until > now else until + timedelta(days=1)
    try:
        until = datetime.fromisoformat(text)
    except ValueError as error:
        raise CliError(
            f"{text} is not a time such as 18:00 or 2026-12-24T08:00.", ExitCode.USAGE
        ) from error
    return until if until.tzinfo is not None else until.astimezone()


def pause_end(for_: str | None, until: str | None) -> datetime | None:
    """When the pause asked for ends, if it does."""
    if for_ is not None and until is not None:
        raise CliError("Give one of --for and --until.", ExitCode.USAGE)
    now = datetime.now().astimezone()
    if for_ is not None:
        return now + parse_duration(for_)
    if until is not None:
        return parse_until(until, now)
    return None


def local(moment: datetime | None) -> str:
    """The time in local time, to the minute."""
    if moment is None:
        return ""
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def describe_pause(pause: QueuePause) -> str:
    """How long the pause lasts, in words."""
    if pause.until is None:
        return "until it is resumed"
    return f"until {local(pause.until)}"


def pause_queue(
    control: TaskControlService,
    queue: str,
    for_: str | None,
    until: str | None,
    reason: str | None,
    json: bool,
) -> None:
    """Pause a queue and say until when."""
    try:
        pause = control.pause(queue, reason, getpass.getuser(), pause_end(for_, until))
    except ValueError as error:
        raise CliError(str(error), ExitCode.USAGE) from error
    if json:
        print_json(pause)
        return
    typer.echo(
        f"Paused queue {queue} {describe_pause(pause)}. Its workers take no new "
        "jobs once they notice, within task.pause_poll_interval seconds (10 by "
        "default), and let the jobs they run finish."
    )


def resume_queue(control: TaskControlService, queue: str, json: bool) -> None:
    """End the pause of a queue."""
    pause = control.resume(queue)
    if json:
        print_json(pause)
        return
    typer.echo(f"Resumed queue {queue}, paused since {local(pause.paused_at)}.")


def list_pauses(control: TaskControlService, json: bool) -> None:
    """Print the queues paused, oldest pause first."""
    pauses = control.get_pauses()
    if json:
        print_json(pauses)
        return
    if not pauses:
        typer.echo("No queue is paused.")
        return
    print_table(
        ("queue", "since", "until", "by", "reason"),
        [
            (
                pause.queue,
                local(pause.paused_at),
                local(pause.until) or "when resumed",
                pause.paused_by,
                pause.reason,
            )
            for pause in pauses
        ],
    )


@app.command("pause")
def pause_command(
    queue: QueueArgument,
    for_: ForOption = None,
    until: UntilOption = None,
    reason: ReasonOption = None,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Pause a queue: its workers take no new jobs, and let those they run
    finish.

    The jobs waiting stay in the queue as they are, to be taken once the pause
    ends, by `task resume` or at the end given by --for or --until.
    """
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        pause_queue(container.get(TaskControlService), queue, for_, until, reason, json)


@app.command("resume")
def resume_command(
    queue: QueueArgument, db_uri: DbUri = "", json: Json = False
) -> None:
    """End the pause of a queue."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        resume_queue(container.get(TaskControlService), queue, json)


@app.command("pauses")
def pauses_command(db_uri: DbUri = "", json: Json = False) -> None:
    """List the queues paused, oldest pause first."""
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        list_pauses(container.get(TaskControlService), json)


PRIORITY_STEP = 5
"""How much --raise and --lower move a job's priority: half the step between
the task priorities, so that the jobs go before or after the rest of their kind
but not past work of another kind."""

ApplyPriority = Annotated[
    bool,
    typer.Option(
        "--apply",
        help="Change the priorities. Without it the jobs waiting that would "
        "change are counted and nothing is changed.",
    ),
]
SelectQueueOption = Annotated[
    str | None, typer.Option("--queue", help="Only jobs in this queue.")
]
SelectTaskOption = Annotated[
    str | None,
    typer.Option(
        "--task", help="Only jobs of this task, by its full name or the last part."
    ),
]
ProjectSelectOption = Annotated[
    UUID | None, typer.Option("--project", help="Only jobs of this project.")
]
BatchSelectOption = Annotated[
    UUID | None, typer.Option("--batch", help="Only jobs of this batch.")
]


def task_by_name(task_app: TaskApp, task: str) -> str:
    """The full name of the task, given in full or by the last part."""
    if task in task_app.tasks:
        return task
    matching = [name for name in task_app.tasks if name.rsplit(":", 1)[-1] == task]
    if len(matching) != 1:
        raise CliError(f"There is no task {task}.", ExitCode.USAGE)
    return matching[0]


def job_selector(
    task_app: TaskApp,
    queue: str | None,
    task: str | None,
    project_uid: UUID | None,
    batch_uid: UUID | None,
) -> JobSelector:
    """The jobs the options choose, the task by its full name or the last part."""
    selector = JobSelector(
        queue=queue,
        task_name=None if task is None else task_by_name(task_app, task),
        project_uid=project_uid,
        batch_uid=batch_uid,
    )
    if selector.is_empty:
        raise CliError("Give --queue, --task, --project or --batch.", ExitCode.USAGE)
    return selector


def priority_of(
    control: TaskControlService,
    raise_priority: bool,
    lower: bool,
    to: int | None,
    reset: bool,
) -> tuple[Callable[[Job], int | None], str]:
    """The priority to give each job, and what that is in words."""
    if [raise_priority, lower, to is not None, reset].count(True) != 1:
        raise CliError(
            "Give one of --raise, --lower, --to and --reset.", ExitCode.USAGE
        )
    if raise_priority:
        return (
            lambda job: job.priority + PRIORITY_STEP
        ), f"raise the priority by {PRIORITY_STEP}"
    if lower:
        return (
            lambda job: job.priority - PRIORITY_STEP
        ), f"lower the priority by {PRIORITY_STEP}"
    if to is not None:
        return (lambda job: to), f"set the priority to {to}"
    return control.task_priority, "set the priority back to that of the task"


def describe_selector(selector: JobSelector) -> str:
    """The jobs chosen, in words, as the options they were chosen by."""
    return ", ".join(
        f"{option} {value}"
        for option, value in (
            ("queue", selector.queue),
            ("task", selector.task_name),
            ("project", selector.project_uid),
            ("batch", selector.batch_uid),
        )
        if value is not None
    )


def prioritize_jobs(
    task_app: TaskApp,
    control: TaskControlService,
    queue: str | None,
    task: str | None,
    project_uid: UUID | None,
    batch_uid: UUID | None,
    raise_priority: bool,
    lower: bool,
    to: int | None,
    reset: bool,
    apply: bool,
    json: bool,
) -> None:
    """Change the priority of the jobs waiting, or count what would change."""
    choose, what = priority_of(control, raise_priority, lower, to, reset)
    selector = job_selector(task_app, queue, task, project_uid, batch_uid)
    change = control.prioritize(selector, choose, apply)
    if json:
        print_json({"applied": apply, "change": change})
        return
    jobs = (
        f"{change.changed} of the {change.waiting} job(s) waiting of "
        f"{describe_selector(selector)}"
    )
    if apply:
        typer.echo(
            f"Changed {jobs}: {what}. Jobs queued later have the priority of "
            "their task."
        )
    else:
        typer.echo(
            f"Would {what} of {jobs}. Nothing was changed: give --apply to change it."
        )
    if change.unknown_task:
        typer.echo(
            f"{change.unknown_task} job(s) of a task the application does not have "
            "were left as they are."
        )


@app.command("prioritize")
def prioritize_command(
    queue: SelectQueueOption = None,
    task: SelectTaskOption = None,
    project: ProjectSelectOption = None,
    batch: BatchSelectOption = None,
    raise_priority: Annotated[
        bool,
        typer.Option(
            "--raise",
            help=f"Raise each job's priority by {PRIORITY_STEP}, ahead of the "
            "rest of its kind.",
        ),
    ] = False,
    lower: Annotated[
        bool,
        typer.Option(
            "--lower",
            help=f"Lower each job's priority by {PRIORITY_STEP}, behind the rest "
            "of its kind.",
        ),
    ] = False,
    to: Annotated[
        int | None, typer.Option("--to", help="Give each job this priority.")
    ] = None,
    reset: Annotated[
        bool,
        typer.Option("--reset", help="Give each job the priority of its task."),
    ] = False,
    apply: ApplyPriority = False,
    db_uri: DbUri = "",
    json: Json = False,
) -> None:
    """Change the priority of the jobs waiting, such as to have one batch done
    before another.

    Changes the jobs waiting now that match every option given. They keep
    their place among the jobs of the same priority. Jobs queued later have
    the priority of their task. Without --apply the jobs that would change are
    counted.
    """
    with ApplicationContainer.open(db_uri, with_queue=True) as container:
        prioritize_jobs(
            container.get(TaskApp),
            container.get(TaskControlService),
            queue,
            task,
            project,
            batch,
            raise_priority,
            lower,
            to,
            reset,
            apply,
            json,
        )
