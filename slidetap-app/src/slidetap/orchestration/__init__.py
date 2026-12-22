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

"""Services that carry out what is asked of a project or a batch, through the
task queue.

They put the services of :mod:`slidetap.services` together with the
:class:`~slidetap.task.Scheduler`: searching a batch, processing and storing
its images, exporting, deleting, remapping, migrating, and pausing the
queues and changing the priority of the work waiting in them. The web app and the
``slidetap`` command both reach them, so that a batch is processed the same way
whoever asks.

They sit apart from :mod:`slidetap.services` because they defer tasks, and the
tasks use those services.
"""

from dishka import Provider, Scope

from slidetap.orchestration.deletion_service import DeletionService
from slidetap.orchestration.image_pipeline_service import ImagePipelineService
from slidetap.orchestration.metadata_export_service import MetadataExportService
from slidetap.orchestration.metadata_import_service import MetadataImportService
from slidetap.orchestration.remap_service import ProjectRemap, RemapService
from slidetap.orchestration.schema_migration_service import SchemaMigrationService
from slidetap.orchestration.task_control_service import TaskControlService
from slidetap.orchestration.task_queue_service import TaskQueueService
from slidetap.services import JobScopeService, QueuePauseService
from slidetap.task.scheduler import Scheduler


def provide_orchestration(provider: Provider) -> None:
    """Have a provider give the scheduler and the orchestration services.

    They need the Procrastinate app, which
    :class:`~slidetap.task.ProcrastinateAppProvider` gives.

    Parameters
    ----------
    provider: Provider
        An APP-scoped provider to give them.
    """
    provider.provide(Scheduler)
    provider.provide(MetadataImportService)
    provider.provide(MetadataExportService)
    provider.provide(ImagePipelineService)
    provider.provide(TaskQueueService)
    provider.provide(TaskControlService)
    provider.provide(QueuePauseService)
    provider.provide(JobScopeService)
    provider.provide(DeletionService)
    provider.provide(RemapService)
    provider.provide(SchemaMigrationService)


class OrchestrationProvider(Provider):
    """Gives the scheduler and the orchestration services, to a container that
    has no :class:`~slidetap.web.WebAppProvider`, which gives them too."""

    def __init__(self):
        super().__init__(scope=Scope.APP)
        provide_orchestration(self)


__all__ = [
    "DeletionService",
    "ImagePipelineService",
    "MetadataExportService",
    "MetadataImportService",
    "OrchestrationProvider",
    "ProjectRemap",
    "RemapService",
    "SchemaMigrationService",
    "TaskControlService",
    "TaskQueueService",
    "provide_orchestration",
]
