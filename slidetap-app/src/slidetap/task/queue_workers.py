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

"""A Procrastinate worker for each queue, taking no new jobs while its queue is
paused."""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor

from procrastinate import App as TaskApp
from procrastinate import signals
from procrastinate.worker import Worker

from slidetap.task.tasks import TaskQueue

logger = logging.getLogger(__name__)


def paused_name(queue: str) -> str:
    """The queue a paused worker is pointed at, which no job is queued in."""
    return f"{queue} (paused)"


class QueueWorkers:
    """Runs a worker for each queue of the application, each with slots of its
    own, and pauses and resumes them as the queues are.

    A paused queue's worker keeps running, so that the jobs it has taken run to
    the end with the worker still sending its heartbeat: a worker that stopped
    would be taken for dead, and its jobs queued again while they still run.
    It is instead pointed at a queue no job is in, which Procrastinate reads
    each time it takes a job.

    Procrastinate runs a sync task, as SlideTap's are, on the event loop's
    default thread pool, so the workers are run with a pool of a thread for
    each slot, and one for reading the pauses.
    """

    def __init__(
        self,
        task_app: TaskApp,
        concurrency_of: Callable[[str], int],
        paused_queues: Callable[[], set[str]],
        poll_interval: float,
        worker_options: Mapping[str, object] | None = None,
    ):
        """
        Parameters
        ----------
        task_app: TaskApp
            The application's Procrastinate app, opened.
        concurrency_of: Callable[[str], int]
            How many jobs of a queue to run in parallel.
        paused_queues: Callable[[], set[str]]
            The queues paused now. Called from a thread.
        poll_interval: float
            Seconds between asking which queues are paused.
        worker_options: Mapping[str, object] | None
            Further options for each worker, such as the stalled worker timeout.
        """
        self._task_app = task_app
        self._paused_queues = paused_queues
        self._poll_interval = poll_interval
        self._workers = {
            queue: Worker(
                app=task_app,
                **{
                    **task_app.worker_defaults,
                    **(worker_options or {}),
                    "queues": [queue],
                    "name": f"worker-{queue}",
                    "concurrency": concurrency_of(queue),
                    "install_signal_handlers": False,
                },  # type: ignore[arg-type]
            )
            for queue in self.queues_of(task_app)
        }
        self._paused: set[str] = set()

    @staticmethod
    def queues_of(task_app: TaskApp) -> list[str]:
        """The queues of SlideTap and of every task the app has, Procrastinate's
        own included."""
        return sorted(
            {str(queue) for queue in TaskQueue}
            | {task.queue for task in task_app.tasks.values()}
        )

    @property
    def threads(self) -> int:
        """The threads the workers need: one for each slot of every queue, and
        one for reading the pauses, so that neither waits for a free thread."""
        return sum(worker.concurrency for worker in self._workers.values()) + 1

    @property
    def workers(self) -> Mapping[str, Worker]:
        """The worker of each queue."""
        return self._workers

    async def run(self) -> None:
        """Run the workers until the process is asked to stop."""
        stop = asyncio.Event()
        with signals.on_stop(stop.set):
            await self.run_until(stop)

    async def run_until(self, stop: asyncio.Event) -> None:
        """Run the workers until the event is set, then stop them, letting the
        jobs running finish.

        The queues paused are read before the workers start, so that a queue
        paused when the process starts takes no job. The event loop is given a
        default thread pool of the threads the workers need.
        """
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=self.threads, thread_name_prefix="job")
        )
        await self.follow_pauses()
        running = {
            queue: asyncio.create_task(worker.run(), name=f"worker {queue}")
            for queue, worker in self._workers.items()
        }
        for queue, worker in self._workers.items():
            logger.info(f"Running queue {queue} with {worker.concurrency} slot(s).")
        try:
            while not stop.is_set():
                failed = [task for task in running.values() if task.done()]
                if failed:
                    raise RuntimeError(
                        f"The worker of queue {failed[0].get_name()} stopped."
                    ) from failed[0].exception()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self._poll_interval)
                if not stop.is_set():
                    await self.follow_pauses()
        finally:
            for worker in self._workers.values():
                worker.stop()
            await asyncio.gather(*running.values(), return_exceptions=True)

    async def follow_pauses(self) -> None:
        """Pause the workers of the queues paused, and resume the others.

        Where the pauses cannot be read, the workers are left as they are.
        """
        try:
            paused = await asyncio.to_thread(self._paused_queues)
        except Exception:
            logger.error(
                "Could not read which queues are paused, leaving the workers as "
                "they are.",
                exc_info=True,
            )
            return
        for queue, worker in self._workers.items():
            if queue in paused and queue not in self._paused:
                worker.queues = [paused_name(queue)]
                logger.info(
                    f"Queue {queue} is paused: taking no new jobs, letting those "
                    "running finish."
                )
            elif queue not in paused and queue in self._paused:
                worker.queues = [queue]
                logger.info(f"Queue {queue} is resumed.")
        self._paused = {queue for queue in paused if queue in self._workers}
