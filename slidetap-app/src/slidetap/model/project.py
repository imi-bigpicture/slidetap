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

"""Project model."""

import datetime
from uuid import UUID

from pydantic import Field

from slidetap.model.attribute import AnyAttribute
from slidetap.model.base_model import CamelCaseBaseModel
from slidetap.model.project_status import ProjectStatus


class Project(CamelCaseBaseModel):
    """Project containing metadata and image attributes."""

    uid: UUID
    name: str
    root_schema_uid: UUID
    schema_uid: UUID
    dataset_uid: UUID
    created: datetime.datetime
    status: ProjectStatus = ProjectStatus.IN_PROGRESS
    status_updated: datetime.datetime | None = None
    """When the status last changed, None if unchanged since this was added."""
    status_message: str | None = None
    """Why an export of the project failed or was refused, None otherwise."""
    valid_attributes: bool | None = None
    attributes: dict[str, AnyAttribute] = Field(default_factory=dict)
    private_attributes: dict[str, AnyAttribute] = Field(default_factory=dict)
    mapper_groups: list[UUID] = Field(default_factory=list)
    exported: datetime.datetime | None = None
    """When an export of the project last completed, None where none has. An
    exported project keeps the schema it was exported with."""

    @property
    def was_exported(self) -> bool:
        """Return True if the project was ever exported, or is being exported."""
        return self.exported is not None or self.status in (
            ProjectStatus.EXPORTING,
            ProjectStatus.EXPORT_COMPLETE,
        )

    storage_folder: str | None = None
    """Folder the project is stored in, claimed the first time it is stored to.

    None until then. Set by the storage service, which keeps it as it is once
    claimed so that renaming the project does not move its storage.
    """
