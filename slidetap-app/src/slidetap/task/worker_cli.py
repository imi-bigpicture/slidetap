#    Copyright 2024 SECTRA AB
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

"""Console-script entry point for the Procrastinate workers.

Reads worker tuning from ``config.yaml`` under ``task:`` (via
:class:`TaskConfig`) and runs a worker for each queue programmatically, so
worker behaviour lives alongside the rest of the app config instead of being
threaded through ``.env`` into the docker-compose ``command:`` array. A queue
paused with ``slidetap task pause`` has its worker take no new jobs until it
is resumed.

Environment:
    ``SLIDETAP_TASK_APP`` — dotted package name whose ``task_app.py``
    exposes ``task_app`` (the configured Procrastinate :class:`App`).
    ``SLIDETAP_CONFIG_FILE`` — path to the YAML config, read by
    :class:`ConfigParser`.
"""

import asyncio
import importlib
import logging
import os

from procrastinate import App as TaskApp

from slidetap.config import ConfigParser, DatabaseConfig, SlideTapConfig, TaskConfig
from slidetap.logging import setup_logging
from slidetap.migrations.cli import assert_up_to_date
from slidetap.services import DatabaseService, QueuePauseService
from slidetap.task.queue_workers import QueueWorkers


def main() -> None:
    parser = ConfigParser.create()
    config = TaskConfig.parse(parser)
    logging.basicConfig(level=config.log_level)
    setup_logging(SlideTapConfig.parse(parser).logging_config)
    database_service = DatabaseService(DatabaseConfig.parse(parser))
    with database_service.get_session() as session:
        assert_up_to_date(session)
    module = importlib.import_module(f"{os.environ['SLIDETAP_TASK_APP']}.task_app")
    task_app: TaskApp = module.task_app
    asyncio.run(run_workers(task_app, config, QueuePauseService(database_service)))


async def run_workers(
    task_app: TaskApp, config: TaskConfig, queue_pause_service: QueuePauseService
) -> None:
    """Run a worker for each queue until the process is asked to stop."""
    async with task_app.open_async():
        await QueueWorkers(
            task_app,
            concurrency_of=config.concurrency_of,
            paused_queues=queue_pause_service.paused_queues,
            poll_interval=config.pause_poll_interval,
            worker_options={"stalled_worker_timeout": config.stalled_worker_timeout},
        ).run()


if __name__ == "__main__":
    main()
