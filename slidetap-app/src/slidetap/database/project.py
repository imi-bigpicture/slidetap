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

"""Project and Sample, Annotations, Observations, Images."""

from __future__ import annotations

import datetime
import logging
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, String, Table, Uuid
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from slidetap.database.attribute import DatabaseAttribute
from slidetap.database.db import Base
from slidetap.database.mapper import DatabaseMapperGroup
from slidetap.model import (
    Batch,
    BatchStatus,
    Dataset,
    Project,
    ProjectStatus,
)


class DatabaseProject(Base):
    """
    A project represents the work of collecting, processing, and curating metadata and
    images in batches to create a dataset.
    """

    # table for mapping many-to-many projects and mappers
    mapper_group_to_project = Table(
        "mapper_group_to_project",
        Base.metadata,
        Column(
            "mapper_group_uid",
            Uuid,
            ForeignKey("mapper_group.uid"),
            primary_key=True,
        ),
        Column(
            "project_uid",
            Uuid,
            ForeignKey("project.uid"),
            primary_key=True,
        ),
    )

    uid: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(128))
    storage_folder: Mapped[str | None] = mapped_column(String(256))
    """Name of the folder the project is stored in, claimed on first use.

    Set the first time storage resolves a folder for the project, and kept as it
    is after that, so that renaming the project does not move where its content
    is stored or orphan what is already stored there.
    """
    status: Mapped[ProjectStatus] = mapped_column(Enum(ProjectStatus))
    status_updated: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    """When the status last changed, kept by `slidetap.database.status_tracking`.
    None if unchanged since the column was added."""
    status_message: Mapped[str | None] = mapped_column(String(512))
    """Why an export of the project failed or was refused, None otherwise."""
    valid_attributes: Mapped[bool | None] = mapped_column(Boolean)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    root_schema_uid: Mapped[UUID] = mapped_column(Uuid)
    schema_uid: Mapped[UUID] = mapped_column(Uuid, index=True)
    default_batch_uid: Mapped[UUID | None] = mapped_column(Uuid)
    created: Mapped[datetime.datetime] = mapped_column(DateTime)
    exported: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    """When an export of the project last completed, None where none has.

    Kept whatever the status is set to after, as an exported project can be
    taken back into progress: what was exported is out there as it was.
    """
    seed: Mapped[UUID | None] = mapped_column(Uuid, default=uuid4)
    """What an importer seeds whatever it derives from the project with.

    Never put on the ``Project`` model this row builds: its only job is to be
    hashed, and it stays useful only for as long as nothing else exposes it.
    Cleared rather than read back once a project is done, see
    :py:meth:`ProjectService.clear_seed`.
    """

    # Relations
    attributes: Mapped[set[DatabaseAttribute[Any, Any]]] = relationship(
        DatabaseAttribute,
        cascade="all, delete-orphan",
        foreign_keys="DatabaseAttribute.attribute_project_uid",
    )
    private_attributes: Mapped[set[DatabaseAttribute[Any, Any]]] = relationship(
        DatabaseAttribute,
        cascade="all, delete-orphan",
        foreign_keys="DatabaseAttribute.private_attribute_project_uid",
    )
    dataset: Mapped[DatabaseDataset] = relationship(
        "DatabaseDataset",
        back_populates="project",
        cascade="all, delete-orphan",
        single_parent=True,
    )
    batches: Mapped[set[DatabaseBatch]] = relationship(
        "DatabaseBatch",
        back_populates="project",
        cascade="all, delete-orphan",
    )
    mapper_groups: Mapped[set[DatabaseMapperGroup]] = relationship(
        "DatabaseMapperGroup",
        secondary=mapper_group_to_project,
    )
    # For relations
    dataset_uid: Mapped[UUID] = mapped_column(Uuid, ForeignKey("dataset.uid"))

    __tablename__ = "project"

    def __init__(
        self,
        name: str,
        root_schema_uid: UUID,
        schema_uid: UUID,
        dataset_uid: UUID,
        created: datetime.datetime,
        attributes: list[DatabaseAttribute] | None = None,
        mapper_groups: list[DatabaseMapperGroup] | None = None,
        uid: UUID | None = None,
    ):
        """Create a project.

        Parameters
        ----------
        name: str
            Name of project.

        """

        super().__init__(
            name=name,
            root_schema_uid=root_schema_uid,
            schema_uid=schema_uid,
            dataset_uid=dataset_uid,
            created=created,
            attributes=set(attributes) if attributes else set(),
            mapper_groups=set(mapper_groups) if mapper_groups else set(),
            status=ProjectStatus.IN_PROGRESS,
            uid=uid if (uid and uid != UUID(int=0)) else uuid4(),
        )

    def __str__(self) -> str:
        return f"Project id: {self.uid}, name {self.name}, status: {self.status}."

    @hybrid_property
    def in_progress(self) -> bool:
        """Return True if project have status 'IN_PROGRESS'."""
        return self.status == ProjectStatus.IN_PROGRESS

    @hybrid_property
    def completed(self) -> bool:
        """Return True if project have status 'COMPLETED'."""
        return self.status == ProjectStatus.COMPLETED

    @hybrid_property
    def exporting(self) -> bool:
        """Return True if project have status 'EXPORTING'."""
        return self.status == ProjectStatus.EXPORTING

    @hybrid_property
    def export_complete(self) -> bool:
        """Return True if project have status 'EXPORT_COMPLETE'."""
        return self.status == ProjectStatus.EXPORT_COMPLETE

    @property
    def was_exported(self) -> bool:
        """Return True if the project was ever exported, or is being exported.

        An export that completed is recorded in `exported`, whatever the status
        is now.
        """
        return self.exported is not None or self.status in (
            ProjectStatus.EXPORTING,
            ProjectStatus.EXPORT_COMPLETE,
        )

    @hybrid_property
    def failed(self) -> bool:
        """Return True if project have status 'FAILED'."""
        return self.status == ProjectStatus.FAILED

    @hybrid_property
    def deleting(self) -> bool:
        return self.status == ProjectStatus.DELETING

    @hybrid_property
    def deleted(self) -> bool:
        return self.status == ProjectStatus.DELETED

    @property
    def valid(self) -> bool:
        if not self.valid_attributes:
            logging.getLogger(__name__).info(
                f"Project {self.uid} is not valid as attributes are not valid."
            )
            return False
        return True

    @property
    def model(self) -> Project:
        return Project(
            uid=self.uid,
            name=self.name,
            status=self.status,
            status_updated=self.status_updated,
            status_message=self.status_message,
            valid_attributes=self.valid_attributes,
            attributes={
                attribute.tag: attribute.model for attribute in self.attributes
            },
            private_attributes={
                attribute.tag: attribute.model for attribute in self.private_attributes
            },
            mapper_groups=[group.uid for group in self.mapper_groups],
            root_schema_uid=self.root_schema_uid,
            schema_uid=self.schema_uid,
            dataset_uid=self.dataset_uid,
            created=self.created,
            exported=self.exported,
            storage_folder=self.storage_folder,
        )


class DatabaseDataset(Base):
    """A dataset represents the collection of finalized metadata and images."""

    name: Mapped[str] = mapped_column(String(128))
    storage_folder: Mapped[str | None] = mapped_column(String(256))
    """Name of the bundle folder the dataset is stored in, claimed on first use.

    Set the first time storage resolves a bundle folder for the dataset, and kept
    as it is after that, so that renaming the dataset does not move where its
    content is bundled. Only set when the storage config nests bundles.
    """
    uid: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    valid_attributes: Mapped[bool | None] = mapped_column(Boolean)
    valid_items: Mapped[bool | None] = mapped_column(Boolean)
    schema_uid: Mapped[UUID] = mapped_column(Uuid, index=True)

    # Relations
    project: Mapped[DatabaseProject | None] = relationship(
        DatabaseProject, back_populates="dataset"
    )
    attributes: Mapped[set[DatabaseAttribute[Any, Any]]] = relationship(
        DatabaseAttribute,
        cascade="all, delete-orphan",
        foreign_keys="DatabaseAttribute.attribute_dataset_uid",
    )
    private_attributes: Mapped[set[DatabaseAttribute[Any, Any]]] = relationship(
        DatabaseAttribute,
        cascade="all, delete-orphan",
        foreign_keys="DatabaseAttribute.private_attribute_dataset_uid",
    )
    # For relations
    __tablename__ = "dataset"

    def __init__(
        self,
        name: str,
        schema_uid: UUID,
        uid: UUID | None = None,
        attributes: list[DatabaseAttribute] | None = None,
    ):
        """Create a dataset.

        Parameters
        ----------
        name: str
            Name of project.

        """
        super().__init__(
            name=name,
            schema_uid=schema_uid,
            uid=uid if (uid and uid != UUID(int=0)) else uuid4(),
            attributes=set(attributes) if attributes else set(),
        )

    @property
    def model(self) -> Dataset:
        return Dataset(
            uid=self.uid,
            name=self.name,
            schema_uid=self.schema_uid,
            valid_attributes=self.valid_attributes,
            attributes={
                attribute.tag: attribute.model for attribute in self.attributes
            },
            private_attributes={
                attribute.tag: attribute.model for attribute in self.private_attributes
            },
            storage_folder=self.storage_folder,
        )


class DatabaseBatch(Base):
    """A batch is a collection of items in preparation for a project."""

    name: Mapped[str] = mapped_column(String(128))
    uid: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    status: Mapped[BatchStatus] = mapped_column(Enum(BatchStatus))
    status_updated: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    """When the status last changed, kept by `slidetap.database.status_tracking`.
    None if unchanged since the column was added."""
    status_message: Mapped[str | None] = mapped_column(String(512))
    created: Mapped[datetime.datetime] = mapped_column(DateTime)
    storage_folder: Mapped[str | None] = mapped_column(String(256))
    """Folder of the batch's own bundle, see `Batch.storage_folder`."""

    # Relations
    project: Mapped[DatabaseProject] = relationship(
        DatabaseProject,
        back_populates="batches",
    )
    # For relations
    project_uid: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("project.uid"), index=True
    )

    # For relations
    __tablename__ = "batch"

    def __init__(
        self,
        name: str,
        project_uid: UUID,
        created: datetime.datetime,
        uid: UUID | None = None,
    ):
        """Create a dataset.

        Parameters
        ----------
        name: str
            Name of project.

        """
        super().__init__(
            name=name,
            status=BatchStatus.INITIALIZED,
            project_uid=project_uid,
            created=created,
            uid=uid if (uid and uid != UUID(int=0)) else uuid4(),
        )

    @hybrid_property
    def initialized(self) -> bool:
        """Return True if project have status 'INITIALIZED'."""
        return self.status == BatchStatus.INITIALIZED

    @hybrid_property
    def metadata_searching(self) -> bool:
        """Return True if project have status 'METADATA_SEARCHING'."""
        return self.status == BatchStatus.METADATA_SEARCHING

    @hybrid_property
    def metadata_search_complete(self) -> bool:
        """Return True if project have status 'SEARCH_COMPLETE'."""
        return self.status == BatchStatus.METADATA_SEARCH_COMPLETE

    @hybrid_property
    def image_pre_processing(self) -> bool:
        """Return True if project have status 'IMAGE_PRE_PROCESSING'."""
        return self.status == BatchStatus.IMAGE_PRE_PROCESSING

    @hybrid_property
    def image_pre_processing_complete(self) -> bool:
        """Return True if project have status 'IMAGE_PRE_PROCESSING_COMPLETE'."""
        return self.status == BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE

    @hybrid_property
    def image_post_processing(self) -> bool:
        """Return True if project have status 'IMAGE_POST_PROCESSING'."""
        return self.status == BatchStatus.IMAGE_POST_PROCESSING

    @hybrid_property
    def image_post_processing_complete(self) -> bool:
        """Return True if project have status 'IMAGE_POST_PROCESSING_COMPLETE'."""
        return self.status == BatchStatus.IMAGE_POST_PROCESSING_COMPLETE

    @hybrid_property
    def image_storing(self) -> bool:
        """Return True if batch has status 'IMAGE_STORING'."""
        return self.status == BatchStatus.IMAGE_STORING

    @hybrid_property
    def failed(self) -> bool:
        """Return True if project have status 'FAILED'."""
        return self.status == BatchStatus.FAILED

    @hybrid_property
    def deleting(self) -> bool:
        return self.status == BatchStatus.DELETING

    @hybrid_property
    def deleted(self) -> bool:
        return self.status == BatchStatus.DELETED

    @hybrid_property
    def completed(self) -> bool:
        return self.status == BatchStatus.COMPLETED

    @hybrid_property
    def exporting(self) -> bool:
        return self.status == BatchStatus.EXPORTING

    @hybrid_property
    def exported(self) -> bool:
        return self.status == BatchStatus.EXPORTED

    @property
    def stored_alone(self) -> bool:
        """Whether the batch is stored and exported on its own."""
        return self.storage_folder is not None

    @property
    def model(self) -> Batch:
        return Batch(
            uid=self.uid,
            name=self.name,
            status=self.status,
            status_updated=self.status_updated,
            status_message=self.status_message,
            project_uid=self.project_uid,
            is_default=self.project.default_batch_uid == self.uid,
            created=self.created,
            storage_folder=self.storage_folder,
        )
