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

"""The container of the example application's ``slidetap`` commands."""

from dishka import Container

from slidetap.cli.context import OpenedTaskAppProvider
from slidetap.orchestration import OrchestrationProvider
from slidetap.task import ProcrastinateAppProvider
from slidetap_example import container


def create_container() -> Container:
    """Create the container of the commands: the shared services, and the task
    queue for the commands that queue work, opened when one does."""
    return container.create_container(
        ProcrastinateAppProvider(), OrchestrationProvider(), OpenedTaskAppProvider()
    )
