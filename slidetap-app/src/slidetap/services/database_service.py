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

"""Service for accessing attributes."""

import datetime
import logging
import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import (
    Any,
    ClassVar,
    NamedTuple,
    Optional,
    TypeVar,
    overload,
)
from typing import cast as cast_type
from uuid import UUID

from sqlalchemy import (
    Column,
    ColumnElement,
    FromClause,
    Label,
    Row,
    Select,
    String,
    Table,
    and_,
    bindparam,
    case,
    cast,
    create_engine,
    delete,
    false,
    func,
    not_,
    or_,
    select,
    text,
    true,
    union_all,
    update,
)
from sqlalchemy.engine import CursorResult, ScalarResult
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import (
    InstrumentedAttribute,
    Mapped,
    Session,
    aliased,
    selectin_polymorphic,
    selectinload,
    sessionmaker,
    with_polymorphic,
)

from slidetap.config import DatabaseConfig
from slidetap.database import (
    Base,
    DatabaseAnnotation,
    DatabaseAttribute,
    DatabaseBatch,
    DatabaseBooleanAttribute,
    DatabaseCodeAttribute,
    DatabaseDataset,
    DatabaseDatetimeAttribute,
    DatabaseEnumAttribute,
    DatabaseImage,
    DatabaseImageFile,
    DatabaseItem,
    DatabaseListAttribute,
    DatabaseMapper,
    DatabaseMapperGroup,
    DatabaseMappingItem,
    DatabaseMeasurementAttribute,
    DatabaseMetadataSearchItem,
    DatabaseNumericAttribute,
    DatabaseObjectAttribute,
    DatabaseObservation,
    DatabaseProject,
    DatabaseProjectMigration,
    DatabaseReviewIssue,
    DatabaseSample,
    DatabaseStringAttribute,
    DatabaseUnionAttribute,
    DatabaseUnmappedValue,
    DatabaseVerificationEntry,
    DatabaseVerificationRound,
)
from slidetap.database.change_tracking import direct_parents, stamp_with_ancestors
from slidetap.database.item import DatabaseTag
from slidetap.model import (
    Annotation,
    AnnotationSchema,
    AnyAttribute,
    AnyItem,
    Attribute,
    AttributeSchema,
    AttributeType,
    Batch,
    BatchCreate,
    BatchStatus,
    BooleanAttribute,
    BooleanAttributeSchema,
    CodeAttribute,
    CodeAttributeSchema,
    ColumnSort,
    Dataset,
    DatetimeAttribute,
    DatetimeAttributeSchema,
    EnumAttribute,
    EnumAttributeSchema,
    Image,
    ImageSchema,
    ImageStatus,
    ImageToView,
    Item,
    ItemSchema,
    ItemType,
    ItemValidity,
    ListAttribute,
    ListAttributeSchema,
    Mapper,
    MeasurementAttribute,
    MeasurementAttributeSchema,
    MetadataImportStatus,
    MigrationProgress,
    NumericAttribute,
    NumericAttributeSchema,
    ObjectAttribute,
    ObjectAttributeSchema,
    Observation,
    ObservationSchema,
    Project,
    RejectedValues,
    ReviewIssueSource,
    ReviewStatus,
    Sample,
    SampleSchema,
    StringAttribute,
    StringAttributeSchema,
    UnionAttribute,
    UnionAttributeSchema,
    VerificationPopulation,
    VerificationVerdict,
)
from slidetap.model.table import (
    AttributeFilter,
    AttributeSort,
    AttributeValueField,
    RelationFilter,
    RelationFilterType,
    RelationSort,
    SortType,
)
from slidetap.model.tag import Tag

DatabaseEntity = TypeVar("DatabaseEntity")


def _table_of(model: type[Base]) -> Table:
    """The table a model is mapped to, for statements written against the
    table rather than the model.

    A delete or update written against a model of a joined-table hierarchy
    is written against every table of the hierarchy, which is not what a
    statement that clears one of them wants.
    """
    table = model.__table__
    if not isinstance(table, Table):
        raise TypeError(f"{model.__name__} is not mapped to a table.")
    return table


class ImagePaths(NamedTuple):
    """Where an image's files are, as recorded on the image.

    ``folder_path`` and ``thumbnail_path`` are what the image processing wrote
    down, empty for an image never processed. The identifier names the
    image's download folder, which is not written down anywhere.
    """

    identifier: str
    folder_path: str | None
    thumbnail_path: str | None


class OpenIssues(NamedTuple):
    """What is open on a review unit, as the queue needs to say it."""

    total: int
    """How many issues are open on it."""

    reasons: tuple[str, ...]
    """Why they were raised: what a person is waiting on first, what an import
    reported next, what validation found last, and within each of those the
    most recently raised first.

    As many as a row can carry rather than all of them: a unit can be waiting
    on every image in a batch, and a reviewer reading the queue is choosing
    which case to open, not reading the case from the list.
    """


UNMAPPED_VALUE_LENGTH = 512
"""As much of an unmapped value as is written down.

A mappable value is a phrase from a report, not a report, and one long enough
to overrun this is not a wording anyone will write a mapping key for.
"""


class DatabaseService:
    QUEUED_REASONS = 5
    """How many of a unit's open issues the queue is given the reasons for."""

    STORED_BATCH_STATUSES: ClassVar[frozenset[BatchStatus]] = frozenset(
        {
            BatchStatus.LOCKED,
            BatchStatus.COMPLETED,
            BatchStatus.EXPORTING,
            BatchStatus.EXPORTED,
        }
    )
    """Batch statuses where the images are stored, or locked to be: a locked
    batch holds what goes into its bundle, and is reopened to be changed.
    Exporting and exported batches are stored in bundles of their own."""

    BUSY_BATCH_STATUSES: ClassVar[frozenset[BatchStatus]] = frozenset(
        {
            BatchStatus.METADATA_SEARCHING,
            BatchStatus.IMAGE_PRE_PROCESSING,
            BatchStatus.IMAGE_POST_PROCESSING,
            BatchStatus.IMAGE_STORING,
        }
    )
    """Batch statuses where a task may be writing to the items."""

    IN_FLIGHT_IMAGE_STATUSES: ClassVar[frozenset[ImageStatus]] = frozenset(
        {
            ImageStatus.DOWNLOADING,
            ImageStatus.PRE_PROCESSING,
            ImageStatus.POST_PROCESSING,
            ImageStatus.STORING,
        }
    )
    """Image statuses where a task is working on the image."""

    def __init__(self, config: DatabaseConfig):
        self._engine = create_engine(self._sqlalchemy_uri(config.uri))
        self._no_autoflush = config.no_autoflush

    @staticmethod
    def _sqlalchemy_uri(uri: str) -> str:
        # Procrastinate's psycopg pool reads SLIDETAP_DBURI as a libpq URL, which
        # rejects SQLAlchemy's `+psycopg` dialect suffix. Keep the env var plain
        # and add the dialect here so SQLAlchemy uses psycopg v3 instead of
        # defaulting to (uninstalled) psycopg2. Some providers emit `postgres://`
        # as an alias; handle both.
        for scheme in ("postgresql://", "postgres://", "postgresql+psycopg2://"):
            if uri.startswith(scheme):
                return "postgresql+psycopg://" + uri[len(scheme) :]
        return uri

    def create_session(self, autoflush: bool = True):
        return sessionmaker(autoflush=autoflush, bind=self._engine)

    @contextmanager
    def get_session(
        self, session: Session | None = None, commit: bool | None = None
    ) -> Iterator[Session]:
        new_session = session is None
        if new_session:
            session = self.create_session()()
        if self._no_autoflush:
            session.autoflush = False
        try:
            yield session
            if (new_session and commit is None) or commit:
                # Commit by default if new session or if commit is explicitly set
                session.commit()
        except Exception:
            if new_session:
                # Roll back our own transaction; caller-owned sessions are
                # the caller's responsibility.
                session.rollback()
            raise
        finally:
            if new_session:
                # Always return the connection to the pool, even on failure.
                session.close()

    def get_project(
        self,
        session: Session,
        project: UUID | Project | DatabaseProject,
    ):
        if isinstance(project, UUID):
            return session.get_one(DatabaseProject, project)
        elif isinstance(project, Project):
            return session.get_one(DatabaseProject, project.uid)
        return project

    def get_optional_project(
        self,
        session: Session,
        project: UUID | Project | DatabaseProject,
    ) -> DatabaseProject | None:
        if isinstance(project, UUID):
            return session.get(DatabaseProject, project)
        elif isinstance(project, Project):
            return session.get(DatabaseProject, project.uid)
        return project

    def get_optional_project_for_update(
        self,
        session: Session,
        project_uid: UUID,
    ) -> DatabaseProject | None:
        """Get a project with its row locked (SELECT FOR UPDATE).

        Parameters
        ----------
        session: Session
            The session to lock it in.
        project_uid: UUID
            The uid of the project.

        Returns
        -------
        DatabaseProject | None
            The project, or None where there is no such project.
        """
        return session.get(DatabaseProject, project_uid, with_for_update=True)

    def get_project_migration(
        self,
        session: Session,
        project_uid: UUID,
    ) -> DatabaseProjectMigration:
        """Get the migration of a project.

        Parameters
        ----------
        session: Session
            The session to get it in.
        project_uid: UUID
            The uid of the project.

        Returns
        -------
        DatabaseProjectMigration
            The migration.

        Raises
        ------
        NoResultFound
            If the project has no migration.
        """
        return session.scalars(
            select(DatabaseProjectMigration).filter_by(project_uid=project_uid)
        ).one()

    def get_optional_project_migration(
        self,
        session: Session,
        project_uid: UUID,
    ) -> DatabaseProjectMigration | None:
        """Get the migration of a project, if it has one.

        Parameters
        ----------
        session: Session
            The session to get it in.
        project_uid: UUID
            The uid of the project.

        Returns
        -------
        DatabaseProjectMigration | None
            The migration, or None where the project has none.
        """
        return session.scalars(
            select(DatabaseProjectMigration).filter_by(project_uid=project_uid)
        ).one_or_none()

    def get_all_projects(
        self,
        session: Session,
        root_schema_uid: UUID | None = None,
        load_relations: bool = False,
    ) -> Iterable[DatabaseProject]:
        query = select(DatabaseProject)
        if root_schema_uid is not None:
            query = query.filter_by(root_schema_uid=root_schema_uid)
        if load_relations:
            query = query.options(
                selectinload(DatabaseProject.attributes),
                selectinload(DatabaseProject.private_attributes),
                selectinload(DatabaseProject.mapper_groups),
            )
        return session.scalars(query)

    def get_dataset(
        self,
        session: Session,
        dataset: UUID | Dataset | DatabaseDataset,
    ):
        database_dataset = self.get_optional_dataset(session, dataset)
        if database_dataset is None:
            raise ValueError(f"Dataset with uid {dataset} does not exist")
        return database_dataset

    def get_optional_dataset(
        self,
        session: Session,
        dataset: UUID | Dataset | DatabaseDataset,
    ) -> DatabaseDataset | None:
        if isinstance(dataset, UUID):
            return session.get(DatabaseDataset, dataset)
        elif isinstance(dataset, Dataset):
            return session.get(DatabaseDataset, dataset.uid)
        return dataset

    def get_batch(
        self,
        session: Session,
        batch: UUID | Batch | DatabaseBatch,
    ):
        if isinstance(batch, UUID):
            return session.get_one(DatabaseBatch, batch)
        elif isinstance(batch, Batch):
            return session.get_one(DatabaseBatch, batch.uid)
        return batch

    def get_batch_for_update(
        self,
        session: Session,
        batch_uid: UUID,
    ) -> DatabaseBatch:
        """Get batch with a row-level lock (SELECT FOR NO KEY UPDATE).

        The lock leaves rows referencing the batch free to be inserted, so
        holding it only keeps other transactions from changing the batch.
        """
        return session.scalars(
            select(DatabaseBatch)
            .where(DatabaseBatch.uid == batch_uid)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        ).one()

    def get_optional_batch(
        self,
        session: Session,
        batch: UUID | Batch | DatabaseBatch,
    ):
        if isinstance(batch, UUID):
            return session.get(DatabaseBatch, batch)
        elif isinstance(batch, Batch):
            return session.get(DatabaseBatch, batch.uid)
        return batch

    def get_metadata_search_items_in_batch(
        self,
        session: Session,
        batch_uid: UUID,
        schema_uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseMetadataSearchItem]:
        """Get the metadata search items of a batch.

        Parameters
        ----------
        session: Session
            The session to get them in.
        batch_uid: UUID
            The uid of the batch.
        schema_uids: Collection[UUID] | None = None
            The item schemas to get the search items of, or None for all.

        Returns
        -------
        Iterable[DatabaseMetadataSearchItem]
            The search items of the batch.
        """
        query = select(DatabaseMetadataSearchItem).filter_by(batch_uid=batch_uid)
        if schema_uids is not None:
            query = query.where(DatabaseMetadataSearchItem.schema_uid.in_(schema_uids))
        return session.scalars(query)

    def get_metadata_search_item(
        self, session: Session, search_item_uid: UUID
    ) -> DatabaseMetadataSearchItem:
        """Get a metadata search item.

        Parameters
        ----------
        session: Session
            The session to get it in.
        search_item_uid: UUID
            The uid of the search item.

        Returns
        -------
        DatabaseMetadataSearchItem
            The search item.

        Raises
        ------
        NoResultFound
            If there is no such search item.
        """
        return session.get_one(DatabaseMetadataSearchItem, search_item_uid)

    def get_attribute(
        self,
        session: Session,
        attribute: UUID | Attribute | DatabaseAttribute,
    ):

        if isinstance(attribute, UUID):
            return session.get_one(DatabaseAttribute, attribute)
        elif isinstance(attribute, Attribute):
            return session.get_one(DatabaseAttribute, attribute.uid)
        return attribute

    def get_attributes_for_schema(
        self,
        session: Session,
        attribute_schema: UUID | AttributeSchema,
    ):
        if isinstance(attribute_schema, AttributeSchema):
            attribute_schema = attribute_schema.uid
        return session.scalars(
            select(DatabaseAttribute).filter_by(schema_uid=attribute_schema)
        )

    _NESTED_MAPPING_ITEM_UID = re.compile(
        r'"mappingItemUid"\s*:\s*"([0-9a-fA-F-]{36})"'
    )
    """A mapping item uid named in the JSON of the attributes a row holds."""

    def get_attribute_uids_mapped_by(
        self,
        session: Session,
        attribute_schema_uid: UUID,
        mapping_item_uids: Collection[UUID],
    ) -> list[UUID]:
        """The attribute rows of a schema that any of the mapping items mapped.

        A row mapped as a whole names its mapping item in a column. A row
        holding other attributes names the mapping items of those in its mapped
        value, which is JSON, and is read as text for their uids. The rows are
        read once, whatever the number of mapping items, and only for the
        columns that name them.
        """
        attribute = cast_type(Table, DatabaseAttribute.__table__)
        holding = [
            cast_type(Table, model.__table__)
            for model in (
                DatabaseObjectAttribute,
                DatabaseListAttribute,
                DatabaseUnionAttribute,
            )
        ]
        joined: FromClause = attribute
        for table in holding:
            joined = joined.outerjoin(table, table.c.uid == attribute.c.uid)
        wanted = {str(uid) for uid in mapping_item_uids}
        query = (
            select(
                attribute.c.uid,
                attribute.c.mapping_item_uid,
                *(
                    cast(table.c.mapped_value, String).label(f"held_{index}")
                    for index, table in enumerate(holding)
                ),
            )
            .select_from(joined)
            .where(attribute.c.schema_uid == attribute_schema_uid)
        )
        found: list[UUID] = []
        for row in session.execute(query):
            values: tuple[Any, ...] = tuple(row)
            mapping_item_uid: UUID | None = values[1]
            texts: Sequence[str | None] = values[2:]
            if (
                mapping_item_uid is not None and str(mapping_item_uid) in wanted
            ) or any(
                named.lower() in wanted
                for text in texts
                if text
                for named in self._NESTED_MAPPING_ITEM_UID.findall(text)
            ):
                found.append(values[0])
        return found

    def get_attributes_with_values(
        self, session: Session, attribute_uids: Collection[UUID]
    ) -> list[DatabaseAttribute]:
        """The attribute rows, loaded with the columns of every attribute type,
        so that reading their models asks the database for nothing more."""
        attribute = with_polymorphic(DatabaseAttribute, "*")
        return list(
            session.scalars(
                select(attribute).where(attribute.uid.in_(list(attribute_uids)))
            )
        )

    def delete_unmapped_values_of(
        self, session: Session, attribute_uids: Collection[UUID]
    ) -> None:
        """Delete what the attribute rows had waiting for a mapping, before it
        is written down again with ``record_unmapped_values(replacing=False)``.

        The session is not searched for the rows deleted, which would be a
        search of every object it holds; what is waiting for a mapping is
        written and counted rather than read back in the session.
        """
        session.execute(
            delete(DatabaseUnmappedValue)
            .where(DatabaseUnmappedValue.root_attribute_uid.in_(list(attribute_uids)))
            .execution_options(synchronize_session=False)
        )

    def get_item(
        self,
        session: Session,
        item: UUID | ItemType | DatabaseItem[ItemType],
    ) -> DatabaseItem[ItemType]:
        database_item = self.get_optional_item(session, item)
        if database_item is None:
            raise ValueError(f"Item with uid {item} does not exist")
        return database_item

    def get_optional_item(
        self,
        session: Session,
        item: UUID | ItemType | DatabaseItem[ItemType],
    ) -> DatabaseItem[ItemType] | None:

        if isinstance(item, UUID):
            return session.get(DatabaseItem, item)
        elif isinstance(item, Item):
            return session.get(DatabaseItem, item.uid)
        return item

    def get_sample(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
    ) -> DatabaseSample:
        database_sample = self.get_optional_sample(session, sample)
        if database_sample is None:
            raise ValueError(f"Sample with uid {sample} does not exist")
        return database_sample

    def get_optional_sample(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
    ):

        if isinstance(sample, UUID):
            return session.get(DatabaseSample, sample)
        elif isinstance(sample, Sample):
            return session.get(DatabaseSample, sample.uid)
        return sample

    def get_image(
        self,
        session: Session,
        image: UUID | Image | DatabaseImage,
    ) -> DatabaseImage:
        database_image = self.get_optional_image(session, image)
        if database_image is None:
            raise ValueError(f"Image with uid {image} does not exist")
        return database_image

    def get_image_for_update(
        self,
        session: Session,
        image_uid: UUID,
    ) -> DatabaseImage:
        """Get image with a row-level lock (SELECT FOR UPDATE)."""
        database_image = session.scalars(
            select(DatabaseImage)
            .where(DatabaseImage.uid == image_uid)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        return database_image

    def get_item_names(
        self,
        session: Session,
        schema_uid: UUID,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> Sequence[tuple[UUID, str, str | None]]:
        """What the items of a schema are called: uid, identifier, pseudonym.

        For callers that only order or name items — building each one in full
        to read three columns loads the attributes of every item with them.
        """
        query = select(
            DatabaseItem.uid, DatabaseItem.identifier, DatabaseItem.pseudonym
        ).where(DatabaseItem.schema_uid == schema_uid)
        if dataset_uid is not None:
            query = query.where(DatabaseItem.dataset_uid == dataset_uid)
        if batch_uid is not None:
            query = query.where(DatabaseItem.batch_uid == batch_uid)
        return [
            (uid, identifier, pseudonym)
            for uid, identifier, pseudonym in session.execute(query).all()
        ]

    def get_items_in_batch(
        self,
        session: Session,
        batch_uid: UUID,
        load_attributes: bool = False,
    ) -> Iterable[DatabaseItem]:
        """Yield every item (any subclass) in a batch.

        Set ``load_attributes=True`` for callers that will iterate each
        item's ``attributes`` relationship (e.g. mapper remap loops) to
        avoid one query per item.
        """
        query = select(DatabaseItem).where(DatabaseItem.batch_uid == batch_uid)
        if load_attributes:
            query = query.options(selectinload(DatabaseItem.attributes))
        return session.scalars(query)

    def get_items_in_dataset(
        self,
        session: Session,
        dataset_uid: UUID,
        load_attributes: bool = False,
        schema_uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseItem]:
        """Yield every item (any subclass) in a dataset, or those of some item
        schemas.

        Set ``load_attributes=True`` for callers that will iterate each
        item's ``attributes`` relationship (e.g. mapper remap loops) to
        avoid one query per item.
        """
        query = select(DatabaseItem).where(DatabaseItem.dataset_uid == dataset_uid)
        if schema_uids is not None:
            query = query.where(DatabaseItem.schema_uid.in_(schema_uids))
        if load_attributes:
            query = query.options(selectinload(DatabaseItem.attributes))
        return session.scalars(query)

    def get_item_chunks_in_dataset(
        self,
        session: Session,
        dataset_uid: UUID,
        schema_uids: Collection[UUID],
        chunk_size: int,
    ) -> Iterator[list[DatabaseItem]]:
        """Yield the items of some item schemas in a dataset in chunks, with
        everything their `model` reads loaded up front.

        Each chunk costs a fixed number of queries whatever its size, rather
        than several per item. A chunk the caller no longer refers to can be
        garbage collected, as long as nothing in it was changed.

        Parameters
        ----------
        session: Session
            The session to read the items in.
        dataset_uid: UUID
            The uid of the dataset.
        schema_uids: Collection[UUID]
            The uids of the item schemas of the items.
        chunk_size: int
            The most items in a chunk.

        Returns
        -------
        Iterator[list[DatabaseItem]]
            The items, in chunks ordered by uid.
        """
        query = (
            select(DatabaseItem)
            .where(
                DatabaseItem.dataset_uid == dataset_uid,
                DatabaseItem.schema_uid.in_(schema_uids),
            )
            .order_by(DatabaseItem.uid)
            .limit(chunk_size)
            .options(*self._item_model_load_options())
        )
        last_uid: UUID | None = None
        while True:
            chunk_query = (
                query if last_uid is None else query.where(DatabaseItem.uid > last_uid)
            )
            chunk = list(session.scalars(chunk_query))
            if not chunk:
                return
            yield chunk
            last_uid = chunk[-1].uid
            if len(chunk) < chunk_size:
                return

    IN_LIST_SIZE: ClassVar[int] = 5000
    """The most values a single IN list is given, well within what a statement
    takes in parameters on Postgres and SQLite."""

    def get_items_with_models_loaded(
        self, session: Session, item_uids: Collection[UUID]
    ) -> dict[UUID, DatabaseItem]:
        """Get items by uid, with everything their `model` reads, and what
        changing their attributes reads, loaded up front.

        Parameters
        ----------
        session: Session
            The session to get them in.
        item_uids: Collection[UUID]
            The uids of the items.

        Returns
        -------
        dict[UUID, DatabaseItem]
            The items found, by uid.
        """
        uids = list(item_uids)
        items: dict[UUID, DatabaseItem] = {}
        for start in range(0, len(uids), self.IN_LIST_SIZE):
            query = (
                select(DatabaseItem)
                .where(DatabaseItem.uid.in_(uids[start : start + self.IN_LIST_SIZE]))
                .options(*self._item_model_load_options())
            )
            items.update((item.uid, item) for item in session.scalars(query))
        return items

    def get_selected_items_with_models_loaded(
        self,
        session: Session,
        dataset_uid: UUID,
        schema_uid: UUID,
        batch_uid: UUID | None = None,
    ) -> dict[UUID, DatabaseItem]:
        """Get the selected items of a schema in a dataset, or in a batch of
        it, with everything their `model` reads loaded up front, in one query
        and the fixed number its load options add.

        Parameters
        ----------
        session: Session
            The session to get them in.
        dataset_uid: UUID
            The uid of the dataset.
        schema_uid: UUID
            The uid of the item schema of the items.
        batch_uid: UUID | None
            Only the items of this batch, when given.

        Returns
        -------
        dict[UUID, DatabaseItem]
            The items, by uid.
        """
        query = select(DatabaseItem).where(
            DatabaseItem.dataset_uid == dataset_uid,
            DatabaseItem.schema_uid == schema_uid,
            DatabaseItem.selected.is_(True),
        )
        if batch_uid is not None:
            query = query.where(DatabaseItem.batch_uid == batch_uid)
        query = query.options(*self._item_model_load_options())
        return {item.uid: item for item in session.scalars(query)}

    def load_ancestors(
        self, session: Session, items: Iterable[DatabaseItem]
    ) -> list[DatabaseItem]:
        """Load everything items hang under, all the way up, a level at a
        time, so that walking up from them reads nothing more.

        Change tracking walks up from every item changed in a flush, and would
        otherwise load the parents of each item it reaches on its own. The
        items must be loaded with their direct relations, as
        `get_items_with_models_loaded` loads them. What the session already
        holds of an ancestor is kept, and only what it has not loaded is.

        Parameters
        ----------
        session: Session
            The session to load them in.
        items: Iterable[DatabaseItem]
            The items.

        Returns
        -------
        list[DatabaseItem]
            The ancestors, to hold on to while they are walked: the session
            holds an unchanged item only while something else does.
        """
        ancestors: list[DatabaseItem] = []
        seen = {item.uid for item in items}
        level = list(items)
        while level:
            above = {
                parent.uid
                for item in level
                for parent in direct_parents(item)
                if parent.uid not in seen
            }
            seen.update(above)
            level = []
            uids = list(above)
            for start in range(0, len(uids), self.IN_LIST_SIZE):
                query = (
                    select(DatabaseItem)
                    .where(
                        DatabaseItem.uid.in_(uids[start : start + self.IN_LIST_SIZE])
                    )
                    .options(*self._item_parent_load_options())
                )
                level.extend(session.scalars(query))
            ancestors.extend(level)
        return ancestors

    def load_descendants(
        self, session: Session, items: Iterable[DatabaseItem]
    ) -> list[DatabaseItem]:
        """Load everything under items, all the way down, a level at a time,
        so that walking down from them, as `walk_item_descendants` does, reads
        nothing more.

        What the session already holds of an item is kept, and only what it
        has not loaded is.

        Parameters
        ----------
        session: Session
            The session to load them in.
        items: Iterable[DatabaseItem]
            The items.

        Returns
        -------
        list[DatabaseItem]
            The items and their descendants, to hold on to while they are
            walked: the session holds an unchanged item only while something
            else does.
        """
        loaded: list[DatabaseItem] = []
        seen: set[UUID] = set()
        level = {item.uid for item in items}
        while level:
            seen.update(level)
            uids = list(level)
            found: list[DatabaseItem] = []
            for start in range(0, len(uids), self.IN_LIST_SIZE):
                query = (
                    select(DatabaseItem)
                    .where(
                        DatabaseItem.uid.in_(uids[start : start + self.IN_LIST_SIZE])
                    )
                    .options(*self._item_child_load_options())
                )
                found.extend(session.scalars(query))
            loaded.extend(found)
            level = {
                child.uid
                for item in found
                for child in self.get_children(item)
                if child.uid not in seen
            }
        return loaded

    @staticmethod
    def _item_child_load_options():
        """The loader options that load what hangs directly under an item."""
        return (
            selectin_polymorphic(
                DatabaseItem,
                (
                    DatabaseSample,
                    DatabaseImage,
                    DatabaseObservation,
                    DatabaseAnnotation,
                ),
            ),
            selectinload(DatabaseSample.children),
            selectinload(DatabaseSample.images),
            selectinload(DatabaseSample.observations),
            selectinload(DatabaseImage.annotations),
            selectinload(DatabaseImage.observations),
            selectinload(DatabaseAnnotation.observations),
        )

    @staticmethod
    def _item_parent_load_options():
        """The loader options that load what an item directly hangs under."""
        return (
            selectin_polymorphic(
                DatabaseItem,
                (
                    DatabaseSample,
                    DatabaseImage,
                    DatabaseObservation,
                    DatabaseAnnotation,
                ),
            ),
            selectinload(DatabaseSample.parents),
            selectinload(DatabaseImage.samples),
            selectinload(DatabaseObservation.sample),
            selectinload(DatabaseObservation.image),
            selectinload(DatabaseObservation.annotation),
            selectinload(DatabaseAnnotation.image),
        )

    def get_existing_mapping_uids(
        self, session: Session, mapping_uids: Collection[UUID]
    ) -> set[UUID]:
        """Get which of some mapping items exist.

        Parameters
        ----------
        session: Session
            The session to look in.
        mapping_uids: Collection[UUID]
            The uids of the mapping items.

        Returns
        -------
        set[UUID]
            The uids of those that exist.
        """
        uids = list(mapping_uids)
        existing: set[UUID] = set()
        for start in range(0, len(uids), self.IN_LIST_SIZE):
            existing.update(
                session.scalars(
                    select(DatabaseMappingItem.uid).where(
                        DatabaseMappingItem.uid.in_(
                            uids[start : start + self.IN_LIST_SIZE]
                        )
                    )
                )
            )
        return existing

    def count_items_in_dataset(
        self,
        session: Session,
        dataset_uid: UUID,
        schema_uids: Collection[UUID] | None = None,
    ) -> int:
        """Count the items in a dataset, or those of some item schemas.

        Parameters
        ----------
        session: Session
            The session to count them in.
        dataset_uid: UUID
            The uid of the dataset.
        schema_uids: Collection[UUID] | None = None
            The uids of the item schemas to count the items of, None for all.

        Returns
        -------
        int
            How many items there are.
        """
        query = select(func.count(DatabaseItem.uid)).where(
            DatabaseItem.dataset_uid == dataset_uid
        )
        if schema_uids is not None:
            query = query.where(DatabaseItem.schema_uid.in_(schema_uids))
        return session.scalar(query) or 0

    PROGRESS_LOCK_TIMEOUT: ClassVar[str] = "2s"
    """How long writing the progress of a migration waits for the row."""

    def set_project_migration_progress(
        self, migration_uid: UUID, progress: MigrationProgress
    ) -> None:
        """Write how far planning or completing a migration has come, in a
        transaction of its own, so that it is seen while the transaction of the
        migration is still open.

        Best effort: progress is never worth failing or holding up the
        migration for. A write that cannot get the row in time is logged and
        left out. SQLite allows one writer at a time, which completing a
        migration is, so nothing is written there.

        Parameters
        ----------
        migration_uid: UUID
            The uid of the migration.
        progress: MigrationProgress
            How far it has come.
        """
        if self._engine.dialect.name == "sqlite":
            return
        try:
            with self.get_session() as session:
                session.execute(
                    text(f"SET LOCAL lock_timeout = '{self.PROGRESS_LOCK_TIMEOUT}'")
                )
                session.execute(
                    update(DatabaseProjectMigration)
                    .where(DatabaseProjectMigration.uid == migration_uid)
                    .values(
                        progress_step=progress.step,
                        progress_done=progress.done,
                        progress_total=progress.total,
                    )
                )
        except OperationalError:
            logging.getLogger(__name__).warning(
                f"The progress of migration {migration_uid} could not be written.",
                exc_info=True,
            )

    @staticmethod
    def _item_model_load_options():
        """The loader options that load everything the `model` of an item
        reads: the columns of its subclass, its attributes with the columns
        of theirs, its tags, and the items it relates to."""
        attribute_subclasses = (
            DatabaseStringAttribute,
            DatabaseEnumAttribute,
            DatabaseDatetimeAttribute,
            DatabaseNumericAttribute,
            DatabaseMeasurementAttribute,
            DatabaseCodeAttribute,
            DatabaseBooleanAttribute,
            DatabaseObjectAttribute,
            DatabaseListAttribute,
            DatabaseUnionAttribute,
        )
        return (
            selectin_polymorphic(
                DatabaseItem,
                (
                    DatabaseSample,
                    DatabaseImage,
                    DatabaseObservation,
                    DatabaseAnnotation,
                ),
            ),
            selectinload(DatabaseItem.attributes).selectin_polymorphic(
                attribute_subclasses
            ),
            selectinload(DatabaseItem.private_attributes).selectin_polymorphic(
                attribute_subclasses
            ),
            selectinload(DatabaseItem.tags),
            selectinload(DatabaseSample.children),
            selectinload(DatabaseSample.parents),
            selectinload(DatabaseSample.images),
            selectinload(DatabaseSample.observations),
            selectinload(DatabaseImage.samples),
            selectinload(DatabaseImage.annotations),
            selectinload(DatabaseImage.observations),
            selectinload(DatabaseImage.files),
            selectinload(DatabaseObservation.image),
            selectinload(DatabaseObservation.sample),
            selectinload(DatabaseObservation.annotation),
            selectinload(DatabaseAnnotation.image),
            selectinload(DatabaseAnnotation.observations),
        )

    def count_items_without_pseudonym(
        self,
        session: Session,
        dataset_uid: UUID,
        schema_uids: Sequence[UUID],
        batch_uid: UUID | None = None,
    ) -> int:
        """How many selected items of these schemas in the dataset, or in one
        batch of it, have none.

        Counted rather than read: the caller is asking whether there are any,
        and a dataset has as many items as it has.
        """
        query = (
            select(func.count())
            .select_from(DatabaseItem)
            .where(
                DatabaseItem.dataset_uid == dataset_uid,
                DatabaseItem.schema_uid.in_(schema_uids),
                DatabaseItem.selected,
                DatabaseItem.pseudonym.is_(None),
            )
        )
        if batch_uid is not None:
            query = query.where(DatabaseItem.batch_uid == batch_uid)
        count = session.scalar(query)
        return count or 0

    def get_private_attributes_in_dataset(
        self,
        session: Session,
        dataset_uid: UUID,
    ) -> ScalarResult[DatabaseAttribute]:
        """Every private attribute of the dataset and of its items."""
        item_uids = select(DatabaseItem.uid).where(
            DatabaseItem.dataset_uid == dataset_uid
        )
        return session.scalars(
            select(DatabaseAttribute).where(
                or_(
                    DatabaseAttribute.private_attribute_item_uid.in_(item_uids),
                    DatabaseAttribute.private_attribute_dataset_uid == dataset_uid,
                )
            )
        )

    def get_private_attribute_schemas_in_dataset(
        self,
        session: Session,
        dataset_uid: UUID,
    ) -> list[tuple[UUID | None, UUID]]:
        """Which private attribute schemas the dataset and its items hold.

        One row per owner schema and attribute schema: the item schema uid, or
        None for the dataset's own, and the attribute schema uid.
        """
        item_rows = session.execute(
            select(DatabaseItem.schema_uid, DatabaseAttribute.schema_uid)
            .distinct()
            .join(
                DatabaseItem,
                DatabaseAttribute.private_attribute_item_uid == DatabaseItem.uid,
            )
            .where(DatabaseItem.dataset_uid == dataset_uid)
        )
        dataset_rows = session.scalars(
            select(DatabaseAttribute.schema_uid)
            .distinct()
            .where(DatabaseAttribute.private_attribute_dataset_uid == dataset_uid)
        )
        return [
            *(
                (item_schema_uid, attribute_schema_uid)
                for item_schema_uid, attribute_schema_uid in item_rows
            ),
            *((None, attribute_schema_uid) for attribute_schema_uid in dataset_rows),
        ]

    def walk_item_descendants(
        self,
        root: DatabaseItem,
    ) -> Iterable[DatabaseItem]:
        """Yield ``root`` plus every descendant once, de-duped by uid.

        Sample → child samples + images + observations.
        Image  → annotations + observations.
        Annotation → observations.
        Observation → leaf.
        """
        visited: set[UUID] = set()
        stack: list[DatabaseItem] = [root]
        while stack:
            item = stack.pop()
            if item.uid in visited:
                continue
            visited.add(item.uid)
            yield item
            stack.extend(self.get_children(item))

    @classmethod
    def get_related(cls, item: DatabaseItem) -> Iterable[DatabaseItem]:
        """Everything ``item`` hangs under or has hanging under it.

        Parameters
        ----------
        item: DatabaseItem
            The item.

        Returns
        -------
        Iterable[DatabaseItem]
            What it hangs directly under, and what hangs directly under it.
        """
        return [*direct_parents(item), *cls.get_children(item)]

    def get_deleted_items_depended_on(
        self,
        session: Session,
        batch: DatabaseBatch,
        schemas: Iterable[ItemSchema],
    ) -> list[DatabaseItem]:
        """Items of other batches that items of ``batch`` in the project depend
        on, directly or through other items, and that are deleted, frozen or
        not locked.

        A search finds an item it already has by identifier and puts what it
        finds under it, also when the item was deleted in the batch that first
        found it. What is deleted only because its batch is locked is left out,
        since nothing can be decided about it. Deleted items of the batch are
        not counted: decided about, or deleted in Curate, nothing in the
        project depends on them.

        Parameters
        ----------
        session: Session
            Session to look in.
        batch: DatabaseBatch
            Batch whose items are looked above.
        schemas: Iterable[ItemSchema]
            The item schemas of the batch's project.

        Returns
        -------
        list[DatabaseItem]
            The deleted items, each once.
        """
        level: list[DatabaseItem] = [
            item
            for schema in schemas
            for item in self.get_items(session=session, schema=schema, batch=batch)
            if item.selected
        ]
        visited = {item.uid for item in level}
        found: dict[UUID, DatabaseItem] = {}
        while level:
            above: list[DatabaseItem] = []
            for current in level:
                for parent in self.get_parents(current):
                    if parent.uid in visited:
                        continue
                    visited.add(parent.uid)
                    above.append(parent)
                    if not parent.selected and (parent.frozen or not parent.locked):
                        found[parent.uid] = parent
            level = above
        return list(found.values())

    @staticmethod
    def set_item_locked(item: DatabaseItem, locked: bool) -> None:
        """Lock or unlock ``item`` with its attributes."""
        item.locked = locked
        for attribute in item.attributes:
            attribute.locked = locked

    @classmethod
    def freeze_item(cls, item: DatabaseItem) -> None:
        """Mark ``item`` frozen, and lock it with its attributes."""
        item.frozen = True
        cls.set_item_locked(item, True)

    @classmethod
    def unfreeze_item(cls, item: DatabaseItem) -> None:
        """Clear the frozen mark from ``item``, and unlock it with its
        attributes."""
        item.frozen = False
        cls.set_item_locked(item, False)

    @staticmethod
    def get_parents(item: DatabaseItem) -> Iterable[DatabaseItem]:
        """Everything ``item`` hangs directly under, in no particular order.

        Sample → parent samples.
        Image  → samples.
        Annotation → image.
        Observation → the sample, image or annotation it is made on.
        """
        return direct_parents(item)

    @staticmethod
    def get_children(item: DatabaseItem) -> Iterable[DatabaseItem]:
        """Everything hanging directly under ``item``, in no particular order.

        Sample → child samples + images + observations.
        Image  → annotations + observations.
        Annotation → observations.
        Observation → leaf.
        """
        if isinstance(item, DatabaseSample):
            return [*item.children, *item.images, *item.observations]
        if isinstance(item, DatabaseImage):
            return [*item.annotations, *item.observations]
        if isinstance(item, DatabaseAnnotation):
            return list(item.observations)
        return []

    def get_ancestor(
        self,
        item: DatabaseItem,
        schema_uids: set[UUID],
    ) -> DatabaseItem | None:
        """The nearest thing ``item`` hangs under of one of these schemas.

        ``None`` where it hangs under nothing of the kind. An item can hang
        under parents of several kinds at once, so the search is breadth first
        and the nearest is the one returned.
        """
        return next(
            (
                ancestor
                for ancestor in self._walk_item_ancestors(item)
                if ancestor.schema_uid in schema_uids
            ),
            None,
        )

    def _walk_item_ancestors(
        self,
        item: DatabaseItem,
    ) -> Iterable[DatabaseItem]:
        """Yield everything ``item`` hangs under, nearest first, once each.

        The reverse of :py:meth:`walk_item_descendants`, breadth first.
        """
        visited = {item.uid}
        level: list[DatabaseItem] = [item]
        while level:
            above: list[DatabaseItem] = []
            for current in level:
                for parent in self._direct_parents(current):
                    if parent.uid in visited:
                        continue
                    visited.add(parent.uid)
                    above.append(parent)
            yield from above
            level = above

    @staticmethod
    def _direct_parents(item: DatabaseItem) -> Iterable[DatabaseItem]:
        return direct_parents(item)

    def get_optional_image(
        self,
        session: Session,
        image: UUID | Image | DatabaseImage,
    ):

        if isinstance(image, UUID):
            return session.get(DatabaseImage, image)
        elif isinstance(image, Image):
            return session.get(DatabaseImage, image.uid)
        return image

    def get_image_to_view(self, session: Session, uid: UUID) -> ImageToView | None:
        """The image as viewing it reads it, or None if there is no such image.

        Read as the columns it needs alone, as it is read for every tile.
        """
        rows = session.execute(
            select(
                DatabaseImage.status,
                DatabaseImage.format,
                DatabaseImage.folder_path,
                DatabaseImage.thumbnail_path,
                DatabaseImage.external_identifier,
                DatabaseImageFile.filename,
            )
            .outerjoin(
                DatabaseImageFile, DatabaseImageFile.image_uid == DatabaseImage.uid
            )
            .where(DatabaseImage.uid == uid)
        ).all()
        if not rows:
            return None
        first = rows[0]
        return ImageToView(
            uid=uid,
            status=first.status,
            format=first.format,
            folder_path=first.folder_path,
            thumbnail_path=first.thumbnail_path,
            external_identifier=first.external_identifier,
            filenames=tuple(row.filename for row in rows if row.filename is not None),
        )

    def get_observation(
        self,
        session: Session,
        observation: UUID | Observation | DatabaseObservation,
    ) -> DatabaseObservation:
        database_observation = self.get_optional_observation(session, observation)
        if database_observation is None:
            raise ValueError(f"Observation with uid {observation} does not exist")
        return database_observation

    def get_optional_observation(
        self,
        session: Session,
        observation: UUID | Observation | DatabaseObservation,
    ):

        if isinstance(observation, UUID):
            return session.get(DatabaseObservation, observation)
        elif isinstance(observation, Observation):
            return session.get(DatabaseObservation, observation.uid)
        return observation

    def get_annotation(
        self,
        session: Session,
        annotation: UUID | Annotation | DatabaseAnnotation,
    ):
        database_annotation = self.get_optional_annotation(session, annotation)
        if database_annotation is None:
            raise ValueError(f"Annotation with uid {annotation} does not exist")
        return database_annotation

    def get_optional_annotation(
        self,
        session: Session,
        annotation: UUID | Annotation | DatabaseAnnotation,
    ):

        if isinstance(annotation, UUID):
            return session.get(DatabaseAnnotation, annotation)
        elif isinstance(annotation, Annotation):
            return session.get(DatabaseAnnotation, annotation.uid)
        return annotation

    def get_sample_children(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
        sample_schema: UUID | SampleSchema | None = None,
        recursive: bool = False,
        selected: bool | None = None,
        valid: bool | None = None,
        review_status: ReviewStatus | None = None,
        batch_uid: UUID | None = None,
    ) -> set["DatabaseSample"]:
        sample = self.get_sample(session, sample)
        if sample.children is None:
            return set()
        if isinstance(sample_schema, SampleSchema):
            sample_schema = sample_schema.uid
        children = set(
            [
                child
                for child in sample.children
                if (sample_schema is None or child.schema_uid == sample_schema)
                and (selected is None or child.selected == selected)
                and (valid is None or child.valid == valid)
                and (batch_uid is None or child.batch_uid == batch_uid)
            ]
        )
        if recursive:
            for child in sample.children:
                children.update(
                    self.get_sample_children(
                        session,
                        child,
                        sample_schema,
                        True,
                        selected,
                        valid,
                        batch_uid=batch_uid,
                    )
                )
        return children

    def get_sample_parents(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
        sample_schema: UUID | SampleSchema,
        recursive: bool = False,
        selected: bool | None = None,
        valid: bool | None = None,
        review_status: ReviewStatus | None = None,
    ) -> set["DatabaseSample"]:
        sample = self.get_sample(session, sample)
        if sample.parents is None:
            return set()
        if isinstance(sample_schema, SampleSchema):
            sample_schema = sample_schema.uid
        parents = set(
            [
                parent
                for parent in sample.parents
                if parent.schema_uid == sample_schema
                and (selected is None or parent.selected == selected)
                and (valid is None or parent.valid == valid)
            ]
        )
        if recursive:
            for parent in sample.parents:
                parents.update(
                    self.get_sample_parents(
                        session,
                        parent,
                        sample_schema,
                        True,
                        selected,
                        valid,
                    )
                )
        return parents

    def get_sample_images(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
        image_schema: UUID | ImageSchema | None = None,
        recursive: bool = False,
        selected: bool | None = None,
        valid: bool | None = None,
        review_status: ReviewStatus | None = None,
    ) -> set[DatabaseImage]:
        sample = self.get_sample(session, sample)
        if len(sample.images) == 0 and not recursive:
            return set()
        if isinstance(image_schema, ImageSchema):
            image_schema = image_schema.uid
        images = set(
            [
                image
                for image in sample.images
                if (image_schema is None or image.schema_uid == image_schema)
                and (selected is None or image.selected == selected)
                and (valid is None or image.valid == valid)
            ]
        )
        if recursive:
            for child in sample.children:
                images.update(
                    self.get_sample_images(
                        session,
                        child,
                        image_schema,
                        True,
                        selected,
                        valid,
                    )
                )
        return images

    def get_observation_samples(
        self,
        session: Session,
        observation: UUID | Observation | DatabaseObservation,
        sample_schema: UUID | SampleSchema | None = None,
        recursive: bool = False,
        selected: bool | None = None,
        valid: bool | None = None,
        review_status: ReviewStatus | None = None,
    ) -> set[DatabaseSample]:
        observation = self.get_observation(session, observation)
        if observation.item is None or isinstance(
            observation.item, (DatabaseImage, DatabaseAnnotation)
        ):
            return set()
        if isinstance(sample_schema, SampleSchema):
            sample_schema = sample_schema.uid
        if isinstance(observation.item, DatabaseSample):
            if observation.item.schema_uid == sample_schema:
                return {observation.item}
            return self.get_sample_children(
                session, observation.item, sample_schema, recursive, selected, valid
            )

        raise ValueError()

    def get_observation_images(
        self,
        session: Session,
        observation: UUID | Observation | DatabaseObservation,
        image_schema: UUID | ImageSchema | None = None,
        recursive: bool = False,
        selected: bool | None = None,
        valid: bool | None = None,
        review_status: ReviewStatus | None = None,
    ) -> set[DatabaseImage]:
        observation = self.get_observation(session, observation)
        if observation.item is None:
            return set()
        if isinstance(image_schema, ImageSchema):
            image_schema = image_schema.uid
        if isinstance(observation.item, DatabaseSample):
            return self.get_sample_images(
                session,
                observation.item,
                image_schema,
                recursive,
                selected,
                valid,
            )
        if isinstance(observation.item, DatabaseImage):
            if (
                (
                    image_schema is not None
                    and observation.item.schema_uid != image_schema
                )
                or (valid is not None and observation.item.valid != valid)
                or (selected is not None and observation.item.selected != selected)
            ):
                return set()
            return {observation.item}
        if isinstance(observation.item, DatabaseAnnotation):
            if observation.item.image is None:
                return set()
            if (
                observation.item.image.schema_uid != image_schema
                or (valid is not None and observation.item.image.valid != valid)
                or (
                    selected is not None and observation.item.image.selected != selected
                )
            ):
                return set()
            return {observation.item.image}
        raise ValueError()

    def get_sample_child(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
        identifier: str,
        schema: UUID | SampleSchema,
    ) -> Optional["DatabaseSample"]:
        return next(
            (
                child
                for child in self.get_sample_children(session, sample, schema)
                if child.identifier == identifier
            ),
            None,
        )

    def get_image_in_sample(
        self,
        session: Session,
        sample: UUID | Sample | DatabaseSample,
        identifier: str,
    ) -> DatabaseImage | None:
        sample = self.get_sample(session, sample)
        return next(
            (image for image in sample.images if image.identifier == identifier), None
        )

    def get_image_samples(
        self,
        session: Session,
        image: UUID | Image | DatabaseImage,
        schema: UUID | SampleSchema | None = None,
    ) -> Iterable[DatabaseSample]:
        image = self.get_image(session, image)
        if isinstance(schema, SampleSchema):
            schema = schema.uid
        return (
            sample
            for sample in image.samples
            if sample.schema_uid == schema or schema is None
        )

    def get_items(
        self,
        session: Session,
        schema: ItemSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        selected: bool | None = None,
        review_status: ReviewStatus | None = None,
    ):
        if isinstance(dataset, (Dataset, DatabaseDataset)):
            dataset = dataset.uid
        if isinstance(batch, (Batch, DatabaseBatch)):
            batch = batch.uid
        query_item = self._item_type_for(schema)
        query = select(query_item)
        if dataset is not None:
            query = query.filter_by(dataset_uid=dataset)
        if batch is not None:
            query = query.filter_by(batch_uid=batch)
        if schema is not None:
            query = query.filter_by(schema_uid=schema.uid)
        if selected is not None:
            query = query.filter_by(selected=selected)
        if review_status is not None:
            query = query.filter_by(review_status=review_status)

        return session.scalars(query)

    def get_images(
        self,
        session: Session,
        schema: ImageSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseImage]:
        return self._query_sort_and_limit_items(
            session,
            select_type=DatabaseImage,
            schema=schema,
            dataset=dataset,
            batch=batch,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            status_filter=status_filter,
            sorting=sorting,
            start=start,
            size=size,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
            load_relations=load_relations,
        )

    def get_samples(
        self,
        session: Session,
        schema: SampleSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseSample]:
        return self._query_sort_and_limit_items(
            session,
            select_type=DatabaseSample,
            schema=schema,
            dataset=dataset,
            batch=batch,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            sorting=sorting,
            start=start,
            size=size,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
            load_relations=load_relations,
        )

    def get_observations(
        self,
        session: Session,
        schema: ObservationSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseObservation]:
        return self._query_sort_and_limit_items(
            session,
            select_type=DatabaseObservation,
            schema=schema,
            dataset=dataset,
            batch=batch,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            sorting=sorting,
            start=start,
            size=size,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
            load_relations=load_relations,
        )

    def get_annotations(
        self,
        session: Session,
        schema: AnnotationSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseAnnotation]:
        return self._query_sort_and_limit_items(
            session,
            select_type=DatabaseAnnotation,
            schema=schema,
            dataset=dataset,
            batch=batch,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            sorting=sorting,
            start=start,
            size=size,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
            load_relations=load_relations,
        )

    def get_item_count(
        self,
        session: Session,
        schema: ItemSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        uids: Collection[UUID] | None = None,
    ) -> int:
        if isinstance(dataset, (Dataset, DatabaseDataset)):
            dataset = dataset.uid
        if isinstance(batch, (Batch, DatabaseBatch)):
            batch = batch.uid
        query_item = self._item_type_for(schema)
        query = self._items_query(
            select(func.count()).select_from(query_item),
            schema=schema,
            dataset_uid=dataset,
            batch_uid=batch,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            status_filter=status_filter,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
        )
        return session.scalars(query).one()

    def get_batches(
        self,
        session: Session,
        project: UUID | Project | DatabaseProject | None,
        status: BatchStatus | None,
        load_relations: bool = False,
    ) -> Iterable[DatabaseBatch]:
        """The batches, optionally of a project and status, ordered by creation
        time and then uid so the order is stable."""
        query = select(DatabaseBatch).order_by(DatabaseBatch.created, DatabaseBatch.uid)
        if project is not None:
            if isinstance(project, (Project, DatabaseProject)):
                project = project.uid
            query = query.where(DatabaseBatch.project_uid == project)
        if status is not None:
            query = query.where(DatabaseBatch.status == status)
        if load_relations:
            query = query.options(selectinload(DatabaseBatch.project))

        return session.scalars(query)

    def get_earliest_batch(
        self,
        session: Session,
        batch_uids: Iterable[UUID],
    ) -> DatabaseBatch:
        """The batch of these created first, by uid where two share a time."""
        return session.scalars(
            select(DatabaseBatch)
            .where(DatabaseBatch.uid.in_(batch_uids))
            .order_by(DatabaseBatch.created, DatabaseBatch.uid)
            .limit(1)
        ).one()

    def get_optional_review_issue(
        self,
        session: Session,
        issue_uid: UUID,
    ) -> DatabaseReviewIssue | None:
        return session.get(DatabaseReviewIssue, issue_uid)

    def get_review_issues(
        self,
        session: Session,
        review_unit: UUID | AnyItem | DatabaseItem,
        include_resolved: bool = False,
    ) -> Iterable[DatabaseReviewIssue]:
        if isinstance(review_unit, (Item, DatabaseItem)):
            review_unit = review_unit.uid
        query = select(DatabaseReviewIssue).filter_by(review_unit_uid=review_unit)
        if not include_resolved:
            query = query.filter(DatabaseReviewIssue.resolved_at.is_(None))
        return session.scalars(query)

    def get_open_issues_for_item(
        self,
        session: Session,
        item: UUID | AnyItem | DatabaseItem,
        source: ReviewIssueSource | None = None,
    ) -> Iterable[DatabaseReviewIssue]:
        """The issues open on an item, rather than on the unit answering for it.

        Asked for by the item, since what settles an issue happens to the item
        it is about: it is curated into being valid, or taken out of the
        project. The unit it is answered on is where it is listed, which is
        what ``get_review_issues`` asks for.
        """
        if isinstance(item, (Item, DatabaseItem)):
            item = item.uid
        query = (
            select(DatabaseReviewIssue)
            .filter_by(item_uid=item)
            .filter(DatabaseReviewIssue.resolved_at.is_(None))
        )
        if source is not None:
            query = query.filter_by(source=source)
        return session.scalars(query)

    def get_open_issues_on_units(
        self,
        session: Session,
        review_units: Iterable[UUID],
    ) -> dict[UUID, OpenIssues]:
        """What is open on each of the given review units.

        One query for the whole queue rather than one per entry, since the
        queue asks this of every row it shows. Units with nothing open are left
        out rather than answered with an empty one.
        """
        uids = list(review_units)
        if not uids:
            return {}
        query = (
            select(
                DatabaseReviewIssue.review_unit_uid,
                DatabaseReviewIssue.source,
                DatabaseReviewIssue.reason,
                DatabaseReviewIssue.raised_at,
            )
            .where(DatabaseReviewIssue.review_unit_uid.in_(uids))
            .where(DatabaseReviewIssue.resolved_at.is_(None))
        )
        rows: dict[UUID, list[tuple[int, datetime.datetime, str]]] = {}
        for unit_uid, source, reason, raised_at in session.execute(query):
            rows.setdefault(unit_uid, []).append(
                (source.queue_priority, raised_at, reason)
            )
        # Ordered here rather than in the query: what comes first is what the
        # source says about itself, which the database has no opinion on.
        return {
            unit_uid: OpenIssues(
                total=len(unit_rows),
                reasons=tuple(
                    reason
                    for _, _, reason in sorted(
                        unit_rows, key=lambda row: (row[0], -row[1].timestamp())
                    )[: self.QUEUED_REASONS]
                ),
            )
            for unit_uid, unit_rows in rows.items()
        }

    def add_review_issue(
        self,
        session: Session,
        item: UUID | AnyItem | DatabaseItem,
        review_unit: UUID | AnyItem | DatabaseItem,
        reason: str,
        source: ReviewIssueSource,
    ) -> DatabaseReviewIssue:
        if isinstance(item, (Item, DatabaseItem)):
            item = item.uid
        if isinstance(review_unit, (Item, DatabaseItem)):
            review_unit = review_unit.uid
        return self._add_to_session(
            session,
            DatabaseReviewIssue(
                item_uid=item,
                review_unit_uid=review_unit,
                reason=reason,
                source=source,
                raised_at=datetime.datetime.now(),
            ),
        )

    def get_verification_rounds(
        self, session: Session, batch_uid: UUID
    ) -> Sequence[DatabaseVerificationRound]:
        """The rounds drawn from a batch, in the order they were drawn."""
        query = (
            select(DatabaseVerificationRound)
            .filter_by(batch_uid=batch_uid)
            .order_by(DatabaseVerificationRound.created_at)
        )
        return session.scalars(query).all()

    def get_optional_verification_entry(
        self, session: Session, entry_uid: UUID
    ) -> DatabaseVerificationEntry | None:
        return session.get(DatabaseVerificationEntry, entry_uid)

    def add_verification_round(
        self,
        session: Session,
        batch_uid: UUID,
        seed: int,
        requested_size: int | None,
        requested_fraction: float | None,
        population: VerificationPopulation | None,
        population_size: int,
        origin_entry_uid: UUID | None,
        unit_uids: Iterable[UUID],
    ) -> DatabaseVerificationRound:
        """Add a round of a batch with a pending entry for each unit it drew.

        Parameters
        ----------
        session: Session
            Session to add it in.
        batch_uid: UUID
            The batch it was drawn from.
        seed: int
            What it was drawn with.
        requested_size: int | None
            How many were asked for, None where a fraction or nothing was.
        requested_fraction: float | None
            What share was asked for, None where a size or nothing was.
        population: VerificationPopulation | None
            How the units it was drawn from were filtered, None for all of them.
        population_size: int
            How many units it was drawn from.
        origin_entry_uid: UUID | None
            The entry whose failure it follows up on, where it does.
        unit_uids: Iterable[UUID]
            The units it drew.
        """
        verification_round = DatabaseVerificationRound(
            batch_uid=batch_uid,
            created_at=datetime.datetime.now(),
            seed=seed,
            requested_size=requested_size,
            requested_fraction=requested_fraction,
            population=population,
            population_size=population_size,
            origin_entry_uid=origin_entry_uid,
            entries=[
                DatabaseVerificationEntry(
                    unit_uid=unit_uid, verdict=VerificationVerdict.PENDING
                )
                for unit_uid in unit_uids
            ],
        )
        return self._add_to_session(session, verification_round)

    def get_undrawn_unit_uids(
        self,
        session: Session,
        schema: ItemSchema,
        batch_uid: UUID,
        population: VerificationPopulation | None = None,
    ) -> list[UUID]:
        """The units of a batch a round can draw from.

        Parameters
        ----------
        session: Session
            Session to look in.
        schema: ItemSchema
            The schema of the review unit.
        batch_uid: UUID
            The batch to draw from.
        population: VerificationPopulation | None
            How to filter the units, every unit where None.

        Returns
        -------
        list[UUID]
            The units in the project that no round has drawn, filtered as the
            population says. Ordered by identifier, so that a seed draws the
            same units from the same population whatever order the database
            keeps them in.
        """
        query_item = self._item_type_for(schema)
        query = self._undrawn_units_query(
            select(query_item.uid).select_from(query_item),
            query_item,
            schema,
            batch_uid,
            population,
        ).order_by(query_item.identifier, query_item.uid)
        return list(session.scalars(query))

    def count_undrawn_units(
        self, session: Session, schema: ItemSchema, batch_uid: UUID
    ) -> int:
        """How many units of a batch no round has drawn, of those in the
        project."""
        query_item = self._item_type_for(schema)
        query = self._undrawn_units_query(
            select(func.count()).select_from(query_item),
            query_item,
            schema,
            batch_uid,
            None,
        )
        return session.scalars(query).one()

    @classmethod
    def _undrawn_units_query(
        cls,
        query: Select,
        query_item: type[DatabaseItem],
        schema: ItemSchema,
        batch_uid: UUID,
        population: VerificationPopulation | None,
    ) -> Select:
        query = cls._items_query(
            query,
            schema=schema,
            batch_uid=batch_uid,
            attributes_filters=(
                population.attribute_filters if population is not None else None
            ),
            relation_filters=(
                population.relation_filters if population is not None else None
            ),
            selected=True,
        )
        return query.where(
            query_item.uid.not_in(select(DatabaseVerificationEntry.unit_uid))
        )

    @staticmethod
    def _item_type_for(schema: ItemSchema) -> type[DatabaseItem]:
        """The database class items of a schema are stored as."""
        if isinstance(schema, SampleSchema):
            return DatabaseSample
        if isinstance(schema, ImageSchema):
            return DatabaseImage
        if isinstance(schema, ObservationSchema):
            return DatabaseObservation
        if isinstance(schema, AnnotationSchema):
            return DatabaseAnnotation
        raise TypeError(f"Unknown schema type {schema}.")

    def delete_items(
        self,
        session: Session,
        schema: ItemSchema,
        batch: UUID | Batch | DatabaseBatch,
    ):
        if isinstance(batch, (Batch, DatabaseBatch)):
            batch = batch.uid
        query = self._items_query(
            select(DatabaseItem),
            schema=schema,
            batch_uid=batch,
        )

        for item in session.scalars(query):
            session.delete(item)
        session.commit()

    @staticmethod
    def _item_uids_of_batches(batch_uids: Sequence[UUID]) -> Select[UUID]:
        """The uids of every item in the batches, as a subquery.

        What the bulk statements below match on, so that none of them has to
        carry the uids themselves: a batch can hold tens of thousands of items,
        and a literal list of that size is a statement of that size.
        """
        item = _table_of(DatabaseItem)
        return select(item.c.uid).where(item.c.batch_uid.in_(batch_uids))

    def _items_held_by_other_batches(self, batch_uid: UUID) -> Select[UUID]:
        """Items of the batch that something in another batch hangs directly
        under.

        Mirrors :meth:`get_children`: a sample is hung under by its child
        samples, its images and its observations, an image by its annotations
        and observations, an annotation by its observations.
        """
        item = _table_of(DatabaseItem)
        observation = _table_of(DatabaseObservation)
        annotation = _table_of(DatabaseAnnotation)
        sample_to_sample = DatabaseSample.sample_to_sample
        sample_to_image = DatabaseImage.sample_to_image

        def parents_of_outside_children(
            link: FromClause, parent: ColumnElement[UUID | None], child: ColumnElement
        ) -> Select[UUID | None]:
            return (
                select(parent)
                .select_from(link.join(item, item.c.uid == child))
                .where(item.c.batch_uid != batch_uid, parent.is_not(None))
            )

        held_by = [
            parents_of_outside_children(
                sample_to_sample,
                sample_to_sample.c.parent_uid,
                sample_to_sample.c.child_uid,
            ),
            parents_of_outside_children(
                sample_to_image,
                sample_to_image.c.sample_uid,
                sample_to_image.c.image_uid,
            ),
            parents_of_outside_children(
                observation, observation.c.sample_uid, observation.c.uid
            ),
            parents_of_outside_children(
                observation, observation.c.image_uid, observation.c.uid
            ),
            parents_of_outside_children(
                observation, observation.c.annotation_uid, observation.c.uid
            ),
            parents_of_outside_children(
                annotation, annotation.c.image_uid, annotation.c.uid
            ),
        ]
        return select(item.c.uid).where(
            item.c.batch_uid == batch_uid,
            or_(*(item.c.uid.in_(parents) for parents in held_by)),
        )

    def selected_samples_without_parent(
        self,
        session: Session,
        batch_uid: UUID,
        child_schema_uid: UUID,
        parent_schema_uid: UUID,
    ) -> list[UUID]:
        """The selected samples of a schema in the batch with no selected parent
        of another, read from the links themselves.

        Not from what validation stored on the samples: a link can go without
        the sample under it being validated again, such as when the parent is
        deleted, and the stored answer then still says it has one.
        """
        item = _table_of(DatabaseItem)
        parent = item.alias("parent")
        sample_to_sample = DatabaseSample.sample_to_sample
        has_parent = (
            select(sample_to_sample.c.parent_uid)
            .join(parent, parent.c.uid == sample_to_sample.c.parent_uid)
            .where(
                sample_to_sample.c.child_uid == item.c.uid,
                parent.c.schema_uid == parent_schema_uid,
                parent.c.selected,
            )
            .exists()
        )
        return list(
            session.scalars(
                select(item.c.uid).where(
                    item.c.batch_uid == batch_uid,
                    item.c.schema_uid == child_schema_uid,
                    item.c.selected,
                    ~has_parent,
                )
            )
        )

    def move_items_held_by_other_batches(
        self,
        session: Session,
        batch_uid: UUID,
        to_batch_uid: UUID,
    ) -> list[UUID]:
        """Hand every item of the batch that another batch hangs off over to
        ``to_batch_uid``, and return their uids.

        Such an item is not the batch's alone to delete: a specimen without its
        being, or an image without its slide, is not something the batch its
        child sits in can be left with. Run to a fixpoint, since handing over an
        image puts it outside the batch, which is what makes the slide above it
        one another batch hangs off.
        """
        if to_batch_uid == batch_uid:
            raise ValueError("Items cannot be handed over to the batch they are in.")
        item = _table_of(DatabaseItem)
        moved: list[UUID] = []
        while True:
            held = list(
                session.scalars(self._items_held_by_other_batches(batch_uid)).all()
            )
            if not held:
                return moved
            session.execute(
                update(item).where(item.c.uid.in_(held)).values(batch_uid=to_batch_uid)
            )
            moved.extend(held)

    def image_paths_in_batch(
        self, session: Session, batch_uid: UUID
    ) -> list["ImagePaths"]:
        """Where the files of every image in the batch are, read as plain
        columns rather than as models: nothing else about the image is needed
        to remove its files."""
        item = _table_of(DatabaseItem)
        image = _table_of(DatabaseImage)
        rows = session.execute(
            select(item.c.identifier, image.c.folder_path, image.c.thumbnail_path)
            .select_from(image.join(item, item.c.uid == image.c.uid))
            .where(item.c.batch_uid == batch_uid)
        )
        return [ImagePaths(*row) for row in rows]

    def delete_items_of_batches(
        self, session: Session, batch_uids: Sequence[UUID]
    ) -> int:
        """Delete every item in the batches, and everything hanging off them,
        in bulk. Returns how many items went.

        Set-based rather than one item at a time: a batch can hold tens of
        thousands of images, and an ORM delete of each loads its relations and
        writes its dependents one row at a time. Driven off what is attached to
        the batches rather than off the schemas the running application has
        loaded, so that an item of a schema that has fallen out of the model
        goes with the batch it sits in.

        Dependents go first, in the order the foreign keys require. The
        database cascades some of them on Postgres but not on SQLite, so every
        table is cleared here rather than left to the database.

        Only the links between samples and images are cut for an item outside
        the batches that hangs off one inside: an observation or annotation
        outside points at what it is on with a column of its own, which is left
        pointing at nothing. The caller hands such parents over to another
        batch first, with :meth:`move_items_held_by_other_batches`, or deletes
        every batch that can hold them at once.
        """
        items = self._item_uids_of_batches(batch_uids)
        verification_round = _table_of(DatabaseVerificationRound)
        rounds = select(verification_round.c.uid).where(
            verification_round.c.batch_uid.in_(batch_uids)
        )
        verification_entry = _table_of(DatabaseVerificationEntry)
        # What verifying raised goes with the rounds, also on a unit handed
        # over to another batch: nothing is left that could pass it again.
        drawn_units = select(verification_entry.c.unit_uid).where(
            verification_entry.c.round_uid.in_(rounds)
        )
        review_issue = _table_of(DatabaseReviewIssue)
        raised_by_verifying = review_issue.c.source == ReviewIssueSource.VERIFICATION
        # Only the units verifying flagged leave the queue with what it
        # raised: one flagged by hand with nothing behind it stays, as
        # everywhere else.
        flagged_by_verifying = list(
            session.scalars(
                select(review_issue.c.review_unit_uid)
                .where(
                    review_issue.c.review_unit_uid.in_(drawn_units),
                    raised_by_verifying,
                    review_issue.c.resolved_at.is_(None),
                )
                .distinct()
            )
        )
        session.execute(
            delete(review_issue).where(
                review_issue.c.review_unit_uid.in_(drawn_units), raised_by_verifying
            )
        )
        item = _table_of(DatabaseItem)
        still_open = (
            select(review_issue.c.uid)
            .where(
                review_issue.c.review_unit_uid == item.c.uid,
                review_issue.c.resolved_at.is_(None),
            )
            .exists()
        )
        session.execute(
            update(item)
            .where(
                item.c.uid.in_(flagged_by_verifying),
                item.c.review_status == ReviewStatus.FLAGGED,
                ~still_open,
            )
            .values(review_status=ReviewStatus.NOT_REVIEWED)
        )
        losing_children = self._items_losing_children_to(session, items)
        session.execute(
            delete(verification_entry).where(
                or_(
                    verification_entry.c.round_uid.in_(rounds),
                    verification_entry.c.unit_uid.in_(items),
                )
            )
        )
        session.execute(
            delete(verification_round).where(
                verification_round.c.batch_uid.in_(batch_uids)
            )
        )
        session.execute(
            delete(review_issue).where(
                or_(
                    review_issue.c.item_uid.in_(items),
                    review_issue.c.review_unit_uid.in_(items),
                )
            )
        )
        item_to_tag = DatabaseItem.item_to_tag
        session.execute(delete(item_to_tag).where(item_to_tag.c.item_uid.in_(items)))
        search_item = _table_of(DatabaseMetadataSearchItem)
        session.execute(
            delete(search_item).where(
                or_(
                    search_item.c.batch_uid.in_(batch_uids),
                    search_item.c.item_uid.in_(items),
                )
            )
        )
        sample_to_sample = DatabaseSample.sample_to_sample
        session.execute(
            delete(sample_to_sample).where(
                or_(
                    sample_to_sample.c.parent_uid.in_(items),
                    sample_to_sample.c.child_uid.in_(items),
                )
            )
        )
        sample_to_image = DatabaseImage.sample_to_image
        session.execute(
            delete(sample_to_image).where(
                or_(
                    sample_to_image.c.sample_uid.in_(items),
                    sample_to_image.c.image_uid.in_(items),
                )
            )
        )
        image_file = _table_of(DatabaseImageFile)
        session.execute(delete(image_file).where(image_file.c.image_uid.in_(items)))

        attribute = _table_of(DatabaseAttribute)
        attributes = select(attribute.c.uid).where(
            or_(
                attribute.c.attribute_item_uid.in_(items),
                attribute.c.private_attribute_item_uid.in_(items),
            )
        )
        unmapped_value = _table_of(DatabaseUnmappedValue)
        session.execute(
            delete(unmapped_value).where(
                unmapped_value.c.root_attribute_uid.in_(attributes)
            )
        )
        # Nested attributes are JSON in their root attribute's row, so the
        # subtables hold only the roots and go by the same uids.
        for attribute_type in (
            DatabaseStringAttribute,
            DatabaseEnumAttribute,
            DatabaseDatetimeAttribute,
            DatabaseNumericAttribute,
            DatabaseMeasurementAttribute,
            DatabaseCodeAttribute,
            DatabaseBooleanAttribute,
            DatabaseObjectAttribute,
            DatabaseListAttribute,
            DatabaseUnionAttribute,
        ):
            subtable = _table_of(attribute_type)
            session.execute(delete(subtable).where(subtable.c.uid.in_(attributes)))
        session.execute(delete(attribute).where(attribute.c.uid.in_(attributes)))

        # Leaves first: an observation can point at an annotation, an
        # annotation at an image, both at a sample.
        for item_type in (
            DatabaseObservation,
            DatabaseAnnotation,
            DatabaseImage,
            DatabaseSample,
        ):
            subtable = _table_of(item_type)
            session.execute(delete(subtable).where(subtable.c.uid.in_(items)))
        item = _table_of(DatabaseItem)
        result = session.execute(delete(item).where(item.c.batch_uid.in_(batch_uids)))
        if not isinstance(result, CursorResult):
            raise TypeError("A delete statement answers with a cursor result.")
        # Stamped here, since a bulk delete is not seen by what keeps when
        # items changed on flush: what is left above what went has lost it.
        now = datetime.datetime.now()
        stamped: set[UUID] = set()
        for parent in session.scalars(
            select(DatabaseItem).where(DatabaseItem.uid.in_(losing_children))
        ):
            stamp_with_ancestors(parent, now, stamped)
        return result.rowcount

    @staticmethod
    def _items_losing_children_to(session: Session, items: Select[UUID]) -> list[UUID]:
        """The items outside ``items`` that something in ``items`` hangs
        directly under, and that deleting ``items`` takes it from."""
        observation = _table_of(DatabaseObservation)
        annotation = _table_of(DatabaseAnnotation)
        sample_to_sample = DatabaseSample.sample_to_sample
        sample_to_image = DatabaseImage.sample_to_image
        parents = [
            select(sample_to_sample.c.parent_uid).where(
                sample_to_sample.c.child_uid.in_(items)
            ),
            select(sample_to_image.c.sample_uid).where(
                sample_to_image.c.image_uid.in_(items)
            ),
            *(
                select(column).where(observation.c.uid.in_(items), column.is_not(None))
                for column in (
                    observation.c.sample_uid,
                    observation.c.image_uid,
                    observation.c.annotation_uid,
                )
            ),
            select(annotation.c.image_uid).where(
                annotation.c.uid.in_(items), annotation.c.image_uid.is_not(None)
            ),
        ]
        return list(
            {
                parent
                for query in parents
                for parent in session.scalars(query)
                if parent is not None
            }
            - set(session.scalars(items))
        )

    def delete_batch(self, session: Session, batch_uid: UUID) -> None:
        """Delete the batch row. What it holds goes first, with
        :meth:`delete_items_of_batches`."""
        batch = _table_of(DatabaseBatch)
        session.execute(delete(batch).where(batch.c.uid == batch_uid))

    def get_related_sample(
        self,
        session: Session,
        uid: UUID,
        known: Mapping[UUID, DatabaseItem] | None,
    ) -> DatabaseSample:
        """The sample a relation points at, taken from what the caller has
        already created where it is there to be taken.

        ``session.get`` flushes pending state before it queries, so resolving a
        relation through the database writes out whatever is waiting to be
        written -- which, for items added in dependency order, is the very items
        being related. That is what makes a group of items cost one flush each
        instead of one flush between them all. Reading them from the caller's
        own map instead leaves nothing to flush until it says so.
        """
        if known is not None:
            candidate = known.get(uid)
            if isinstance(candidate, DatabaseSample):
                return candidate
        return self.get_sample(session, uid)

    def get_related_image(
        self,
        session: Session,
        uid: UUID,
        known: Mapping[UUID, DatabaseItem] | None,
        optional: bool = False,
    ) -> DatabaseImage | None:
        """The image a relation points at, see :py:meth:`get_related_sample`."""
        if known is not None:
            candidate = known.get(uid)
            if isinstance(candidate, DatabaseImage):
                return candidate
        if optional:
            return self.get_optional_image(session, uid)
        return self.get_image(session, uid)

    def get_related_annotation(
        self,
        session: Session,
        uid: UUID,
        known: Mapping[UUID, DatabaseItem] | None,
    ) -> DatabaseAnnotation:
        """The annotation a relation points at, see
        :py:meth:`get_related_sample`."""
        if known is not None:
            candidate = known.get(uid)
            if isinstance(candidate, DatabaseAnnotation):
                return candidate
        return self.get_annotation(session, uid)

    @overload
    def add_item(
        self,
        session: Session,
        item: Sample,
        attributes: list[DatabaseAttribute],
        private_attributes: list[DatabaseAttribute],
        known: Mapping[UUID, DatabaseItem] | None = None,
    ) -> DatabaseSample: ...
    @overload
    def add_item(
        self,
        session: Session,
        item: Image,
        attributes: list[DatabaseAttribute],
        private_attributes: list[DatabaseAttribute],
        known: Mapping[UUID, DatabaseItem] | None = None,
    ) -> DatabaseImage: ...
    @overload
    def add_item(
        self,
        session: Session,
        item: Annotation,
        attributes: list[DatabaseAttribute],
        private_attributes: list[DatabaseAttribute],
        known: Mapping[UUID, DatabaseItem] | None = None,
    ) -> DatabaseAnnotation: ...
    @overload
    def add_item(
        self,
        session: Session,
        item: Observation,
        attributes: list[DatabaseAttribute],
        private_attributes: list[DatabaseAttribute],
        known: Mapping[UUID, DatabaseItem] | None = None,
    ) -> DatabaseObservation: ...
    def add_item(
        self,
        session: Session,
        item: AnyItem,
        attributes: list[DatabaseAttribute],
        private_attributes: list[DatabaseAttribute],
        known: Mapping[UUID, DatabaseItem] | None = None,
    ) -> DatabaseItem:
        if isinstance(item, Sample):
            return self._add_to_session(
                session,
                DatabaseSample(
                    item.dataset_uid,
                    item.batch_uid,
                    item.schema_uid,
                    item.identifier,
                    name=item.name,
                    external_identifier=item.external_identifier,
                    pseudonym=item.pseudonym,
                    parents=[
                        parent
                        for parent in [
                            self.get_related_sample(session, parent, known)
                            for schema in item.parents.values()
                            for parent in schema
                        ]
                        if parent is not None
                    ],
                    children=[
                        child
                        for child in [
                            self.get_related_sample(session, child, known)
                            for schema in item.children.values()
                            for child in schema
                        ]
                        if child is not None
                    ],
                    attributes=attributes,
                    private_attributes=private_attributes,
                    comment=item.comment,
                    uid=item.uid,
                ),
            )
        if isinstance(item, Image):
            image = DatabaseImage(
                item.dataset_uid,
                item.batch_uid,
                item.schema_uid,
                item.identifier,
                name=item.name,
                external_identifier=item.external_identifier,
                pseudonym=item.pseudonym,
                samples=[
                    sample
                    for sample in [
                        self.get_related_sample(session, sample, known)
                        for schema in item.samples.values()
                        for sample in schema
                    ]
                    if sample is not None
                ],
                attributes=attributes,
                private_attributes=private_attributes,
                folder_path=item.folder_path,
                thumbnail_path=item.thumbnail_path,
                format=item.format,
                comment=item.comment,
                uid=item.uid,
            )
            image.files = set(
                DatabaseImageFile(image, file.filename) for file in item.files
            )
            return self._add_to_session(session, image)

        if isinstance(item, Annotation):
            image = (
                self.get_related_image(session, item.image[1], known, optional=True)
                if item.image
                else None
            )
            return self._add_to_session(
                session,
                DatabaseAnnotation(
                    item.dataset_uid,
                    item.batch_uid,
                    item.schema_uid,
                    item.identifier,
                    name=item.name,
                    external_identifier=item.external_identifier,
                    pseudonym=item.pseudonym,
                    image=image,
                    attributes=attributes,
                    private_attributes=private_attributes,
                    comment=item.comment,
                    uid=item.uid,
                ),
            )
        if isinstance(item, Observation):
            if item.sample is not None:
                observation_item = self.get_related_sample(
                    session, item.sample[1], known
                )
            elif item.image is not None:
                observation_item = self.get_related_image(session, item.image[1], known)
            elif item.annotation is not None:
                observation_item = self.get_related_annotation(
                    session, item.annotation[1], known
                )
            else:
                observation_item = None
            return self._add_to_session(
                session,
                DatabaseObservation(
                    item.dataset_uid,
                    item.batch_uid,
                    item.schema_uid,
                    item.identifier,
                    name=item.name,
                    external_identifier=item.external_identifier,
                    pseudonym=item.pseudonym,
                    item=observation_item,
                    attributes=attributes,
                    private_attributes=private_attributes,
                    comment=item.comment,
                    uid=item.uid,
                ),
            )
        raise TypeError(f"Unknown item type {item}.")

    def get_optional_attribute(
        self, session: Session, attribute: UUID | Attribute | DatabaseAttribute
    ) -> DatabaseAttribute | None:
        if isinstance(attribute, UUID):
            return session.get(DatabaseAttribute, attribute)
        elif isinstance(attribute, Attribute):
            return session.get(DatabaseAttribute, attribute.uid)
        return attribute

    def get_optional_attributes(
        self, session: Session, attributes: Iterable[Attribute]
    ) -> dict[UUID, DatabaseAttribute]:
        """Those of the given attributes that are already stored, by uid.

        One query for the group, for a caller about to create-or-update all of
        them: looked up one at a time it is a primary key round trip each, and
        an item carries them by the hundred. Attributes not stored yet are
        absent from the result, same answer as ``None`` from
        :py:meth:`get_optional_attribute`.
        """
        uids = {attribute.uid for attribute in attributes}
        if not uids:
            return {}
        return {
            attribute.uid: attribute
            for attribute in session.scalars(
                select(DatabaseAttribute).where(DatabaseAttribute.uid.in_(uids))
            )
        }

    @classmethod
    def unmapped_under(
        cls, attribute: AnyAttribute | DatabaseAttribute
    ) -> Iterator[tuple[UUID, UUID, str]]:
        """Every value under an attribute that no mapping accounts for.

        Follows mapping itself rather than the shape of the data: a value the
        curator has refused is not waiting for a key, and an attribute holding
        a mappable value of its own is not descended into, since mapping does
        not descend into one either.
        """
        if attribute.mappable_value is not None:
            if (
                attribute.mapping_item_uid is None
                # Nothing is refused until the column default is written on
                # insert, so an attribute not yet flushed says None rather than
                # saying nothing is refused.
                and RejectedValues.MAPPABLE
                not in (attribute.rejected or RejectedValues.NONE)
            ):
                yield attribute.uid, attribute.schema_uid, attribute.mappable_value
            return
        children: list[AnyAttribute]
        if isinstance(attribute, (ObjectAttribute, DatabaseObjectAttribute)):
            held_object = attribute.value
            if held_object is None:
                return
            children = list(held_object.values())
        elif isinstance(attribute, (ListAttribute, DatabaseListAttribute)):
            held_list = attribute.value
            if held_list is None:
                return
            children = list(held_list)
        elif isinstance(attribute, (UnionAttribute, DatabaseUnionAttribute)):
            held_union = attribute.value
            if held_union is None:
                return
            children = [held_union]
        else:
            return
        for child in children:
            yield from cls.unmapped_under(child)

    def delete_unmapped_values(
        self,
        session: Session,
        root_attribute_uids: Sequence[UUID],
    ) -> None:
        """Delete the unmapped values recorded for top-level attributes.

        Parameters
        ----------
        session: Session
            The session to delete them in.
        root_attribute_uids: Sequence[UUID]
            The uids of the top-level attributes.
        """
        for start in range(0, len(root_attribute_uids), self.IN_LIST_SIZE):
            session.execute(
                delete(DatabaseUnmappedValue).where(
                    DatabaseUnmappedValue.root_attribute_uid.in_(
                        root_attribute_uids[start : start + self.IN_LIST_SIZE]
                    )
                )
            )

    def record_unmapped_values(
        self,
        attribute: DatabaseAttribute,
        session: Session,
        replacing: bool = True,
    ) -> None:
        """Write down what an attribute carries that has no mapping.

        Called where an attribute row is written, since that is when what it
        holds can have changed. What it contributed before is deleted first, so
        that a value now mapped, or now gone, leaves nothing behind ---
        `replacing` is for an attribute that cannot have contributed anything
        yet, where the delete would be a statement per attribute imported for
        the sake of nothing.
        """
        if replacing:
            session.execute(
                delete(DatabaseUnmappedValue).where(
                    DatabaseUnmappedValue.root_attribute_uid == attribute.uid
                )
            )
        for uid, schema_uid, value in self.unmapped_under(attribute):
            session.add(
                DatabaseUnmappedValue(
                    uid=uid,
                    root_attribute_uid=attribute.uid,
                    schema_uid=schema_uid,
                    value=value[:UNMAPPED_VALUE_LENGTH],
                )
            )

    def unmapped_value_counts(
        self,
        session: Session,
        project_uid: UUID,
        batch_uid: UUID | None = None,
    ) -> list[tuple[UUID, str, int]]:
        """How many items carry each value with no mapping, by attribute schema.

        Counted by item rather than by occurrence: what a curator decides on is
        how many items a mapping key would settle, and an item carrying the
        same wording twice is still one item.
        """
        return [
            (schema_uid, value, items)
            for schema_uid, value, items in session.execute(
                select(
                    DatabaseUnmappedValue.schema_uid,
                    DatabaseUnmappedValue.value,
                    func.count(func.distinct(DatabaseAttribute.attribute_item_uid)),
                )
                .join(
                    DatabaseAttribute,
                    DatabaseAttribute.uid == DatabaseUnmappedValue.root_attribute_uid,
                )
                .join(
                    DatabaseItem,
                    DatabaseItem.uid == DatabaseAttribute.attribute_item_uid,
                )
                .join(DatabaseBatch, DatabaseBatch.uid == DatabaseItem.batch_uid)
                .where(
                    DatabaseBatch.project_uid == project_uid,
                    (
                        DatabaseItem.batch_uid == batch_uid
                        if batch_uid is not None
                        else true()
                    ),
                )
                .group_by(DatabaseUnmappedValue.schema_uid, DatabaseUnmappedValue.value)
            ).all()
        ]

    def get_attributes_with_unmapped_value(
        self,
        session: Session,
        project_uid: UUID,
        attribute_schema_uid: UUID,
        value: str,
        batch_uid: UUID | None = None,
    ) -> Sequence[DatabaseAttribute]:
        """The attributes on items in a project that carry a value with no
        mapping, as one row of `unmapped_value_counts` counts them.

        The attributes hanging directly off the items, since only those are
        rows: a value nested inside one is mapped by mapping the attribute it
        is nested in.
        """
        return session.scalars(
            select(DatabaseAttribute)
            .join(
                DatabaseItem,
                DatabaseItem.uid == DatabaseAttribute.attribute_item_uid,
            )
            .join(DatabaseBatch, DatabaseBatch.uid == DatabaseItem.batch_uid)
            .where(
                DatabaseAttribute.uid.in_(
                    select(DatabaseUnmappedValue.root_attribute_uid).where(
                        DatabaseUnmappedValue.schema_uid == attribute_schema_uid,
                        DatabaseUnmappedValue.value == value,
                    )
                ),
                DatabaseBatch.project_uid == project_uid,
                (
                    DatabaseItem.batch_uid == batch_uid
                    if batch_uid is not None
                    else true()
                ),
            )
        ).all()

    def add_attribute(
        self,
        session: Session,
        attribute: Attribute,
        attribute_schema: AttributeSchema,
    ) -> DatabaseAttribute:
        database_attribute = self._add_attribute_of_value_type(
            session, attribute, attribute_schema
        )
        database_attribute.mapping_item_uid = attribute.mapping_item_uid
        # Nothing to replace: an attribute being added has contributed no value
        # yet, and asking the database to delete what cannot be there would be
        # a statement for every attribute imported.
        self.record_unmapped_values(database_attribute, session, replacing=False)
        return database_attribute

    def _add_attribute_of_value_type(
        self,
        session: Session,
        attribute: Attribute,
        attribute_schema: AttributeSchema,
    ) -> DatabaseAttribute:
        if isinstance(attribute, StringAttribute) and isinstance(
            attribute_schema, StringAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseStringAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, EnumAttribute) and isinstance(
            attribute_schema, EnumAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseEnumAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, DatetimeAttribute) and isinstance(
            attribute_schema, DatetimeAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseDatetimeAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, NumericAttribute) and isinstance(
            attribute_schema, NumericAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseNumericAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, MeasurementAttribute) and isinstance(
            attribute_schema, MeasurementAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseMeasurementAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )

        if isinstance(attribute, CodeAttribute) and isinstance(
            attribute_schema, CodeAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseCodeAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, BooleanAttribute) and isinstance(
            attribute_schema, BooleanAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseBooleanAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, ObjectAttribute) and isinstance(
            attribute_schema, ObjectAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseObjectAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    (
                        dict(attribute.original_value)
                        if attribute.original_value
                        else None
                    ),
                    dict(attribute.updated_value) if attribute.updated_value else None,
                    dict(attribute.mapped_value) if attribute.mapped_value else None,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, ListAttribute) and isinstance(
            attribute_schema, ListAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseListAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        if isinstance(attribute, UnionAttribute) and isinstance(
            attribute_schema, UnionAttributeSchema
        ):
            return self._add_to_session(
                session,
                DatabaseUnionAttribute(
                    attribute_schema.tag,
                    attribute_schema.uid,
                    attribute.original_value,
                    attribute.updated_value,
                    attribute.mapped_value,
                    mappable_value=attribute.mappable_value,
                    display_value=attribute.display_value,
                    uid=attribute.uid,
                ),
            )
        raise NotImplementedError(
            f"Non-implemented create for {attribute} {attribute_schema}"
        )

    def add_batch(self, session: Session, batch: BatchCreate) -> DatabaseBatch:
        return self._add_to_session(
            session,
            DatabaseBatch(
                name=batch.name,
                project_uid=batch.project_uid,
                created=datetime.datetime.now(),
            ),
        )

    def add_dataset(self, session: Session, dataset: Dataset) -> DatabaseDataset:
        return self._add_to_session(
            session,
            DatabaseDataset(
                name=dataset.name,
                schema_uid=dataset.schema_uid,
                uid=dataset.uid,
            ),
        )

    def add_project(self, session: Session, project: Project) -> DatabaseProject:
        mapper_groups = [
            self.get_mapper_group(session, group) for group in project.mapper_groups
        ]
        return self._add_to_session(
            session,
            DatabaseProject(
                name=project.name,
                root_schema_uid=project.root_schema_uid,
                schema_uid=project.schema_uid,
                dataset_uid=project.dataset_uid,
                created=project.created,
                uid=project.uid,
                mapper_groups=mapper_groups,
            ),
        )

    def get_optional_item_by_identifier(
        self,
        session: Session,
        identifier: str,
        schema: UUID | ItemSchema,
        dataset: UUID | Dataset | DatabaseDataset,
        batch: UUID | Batch | DatabaseBatch | None = None,
    ) -> DatabaseItem | None:
        if isinstance(schema, ItemSchema):
            schema = schema.uid
        if isinstance(dataset, (Dataset, DatabaseDataset)):
            dataset = dataset.uid

        query = select(DatabaseItem).filter_by(
            identifier=identifier, schema_uid=schema, dataset_uid=dataset
        )
        if batch is not None:
            if isinstance(batch, (Batch, DatabaseBatch)):
                batch = batch.uid
            query = query.filter_by(batch_uid=batch)

        return session.scalars(query).one_or_none()

    def get_items_by_identifier(
        self, session: Session, items: Iterable[Item]
    ) -> dict[tuple[UUID, UUID, str], DatabaseItem]:
        """Those of the given items that are already stored, keyed by what
        makes an item the same one: dataset, schema and identifier.

        One query for the group, for a caller about to add all of them: asked
        one at a time it is a query per item, and a case brings one per item in
        it. Items not stored yet are absent from the result, same answer as
        ``None`` from :py:meth:`get_optional_item_by_identifier`.
        """
        wanted = {
            (item.dataset_uid, item.schema_uid, item.identifier) for item in items
        }
        if not wanted:
            return {}
        # Matched on dataset and identifier and then narrowed by schema here:
        # a row value comparison would say it in one go, but not on every
        # database this runs on. What it over-fetches is an identifier reused
        # under another schema of the same dataset.
        query = select(DatabaseItem).where(
            DatabaseItem.dataset_uid.in_({dataset for dataset, _, _ in wanted}),
            DatabaseItem.identifier.in_({identifier for _, _, identifier in wanted}),
        )
        found: dict[tuple[UUID, UUID, str], DatabaseItem] = {}
        for database_item in session.scalars(query).unique():
            key = (
                database_item.dataset_uid,
                database_item.schema_uid,
                database_item.identifier,
            )
            if key in wanted:
                found[key] = database_item
        return found

    def get_items_by_pseudonym(
        self, session: Session, items: Iterable[Item]
    ) -> dict[tuple[UUID, UUID, str], DatabaseItem]:
        """Those of the given items whose pseudonym a stored item already
        holds, keyed by dataset, schema and pseudonym.

        The companion of :py:meth:`get_items_by_identifier`, asked once for
        the same group and for the same reason.
        """
        wanted = {
            (item.dataset_uid, item.schema_uid, item.pseudonym)
            for item in items
            if item.pseudonym is not None
        }
        if not wanted:
            return {}
        query = select(DatabaseItem).where(
            DatabaseItem.dataset_uid.in_({dataset for dataset, _, _ in wanted}),
            DatabaseItem.pseudonym.in_({pseudonym for _, _, pseudonym in wanted}),
        )
        found: dict[tuple[UUID, UUID, str], DatabaseItem] = {}
        for database_item in session.scalars(query).unique():
            pseudonym = database_item.pseudonym
            if pseudonym is None:
                continue
            key = (database_item.dataset_uid, database_item.schema_uid, pseudonym)
            if key in wanted:
                found[key] = database_item
        return found

    def get_first_image_for_batch(
        self,
        session: Session,
        batch_uid: UUID,
        include_status: Iterable[ImageStatus] = [],
        exclude_status: Iterable[ImageStatus] = [],
        selected: bool | None = None,
    ) -> DatabaseImage | None:
        """Return an image of the batch, or None if there is none.

        An image is returned if its status is any of `include_status`, when
        given, and none of `exclude_status`.
        """
        query = select(DatabaseImage).filter(DatabaseImage.batch_uid == batch_uid)
        included = list(include_status)
        if included:
            query = query.filter(DatabaseImage.status.in_(included))
        excluded = list(exclude_status)
        if excluded:
            query = query.filter(DatabaseImage.status.notin_(excluded))
        if selected is not None:
            query = query.filter(DatabaseImage.selected == selected)
        return session.scalars(query).first()

    def get_mapping(self, session: Session, mapping_uid: UUID):
        return session.get_one(DatabaseMappingItem, mapping_uid)

    def get_optional_mapping(self, session: Session, mapping_uid: UUID):
        return session.get(DatabaseMappingItem, mapping_uid)

    def get_mapping_for_expression(
        self, session: Session, mapper_uid: UUID, expression: str
    ):
        mapping = self.get_optional_mapping_for_expression(
            session, mapper_uid, expression
        )
        if mapping is None:
            raise ValueError(f"Mapping for expression {expression} does not exist")
        return mapping

    def get_optional_mapping_for_expression(
        self,
        session: Session,
        mapper_uid: UUID,
        expression: str,
    ):
        return session.scalars(
            select(DatabaseMappingItem).filter_by(
                mapper_uid=mapper_uid, expression=expression
            )
        ).one_or_none()

    def get_mappings_for_mapper(self, session: Session, mapper_uid: UUID):
        return session.scalars(
            select(DatabaseMappingItem).filter_by(mapper_uid=mapper_uid)
        )

    def get_mappings_for_mappers(
        self, session: Session, mapper_uids: Iterable[UUID]
    ) -> Iterable[DatabaseMappingItem]:
        return session.scalars(
            select(DatabaseMappingItem)
            .where(DatabaseMappingItem.mapper_uid.in_(list(mapper_uids)))
            .order_by(DatabaseMappingItem.hits.desc(), DatabaseMappingItem.uid)
        )

    def get_mapper_expressions(
        self, session: Session, mapper_uid: UUID
    ) -> Iterable[str]:
        return session.scalars(
            select(DatabaseMappingItem.expression)
            .where(
                DatabaseMappingItem.mapper_uid == mapper_uid,
            )
            .order_by(DatabaseMappingItem.hits.desc(), DatabaseMappingItem.uid)
        )

    def get_mapping_items_for_mappers(
        self, session: Session, mapper_uids: Iterable[UUID]
    ) -> Iterable[DatabaseMappingItem]:
        """Every mapping item of the given mappers, as whole rows.

        For a caller about to map a great many attributes against them: asked
        per attribute it is a query per attribute, and a query in the middle of
        storing a group writes the group out. The whole entity rather than the
        narrow projection the per-attribute lookups use, since the caller that
        wants these wants to answer from them alone -- including the winner's
        attribute payload, which is what it was going to query for next.
        """
        mapper_uids = list(mapper_uids)
        if not mapper_uids:
            return []
        return session.scalars(
            select(DatabaseMappingItem)
            .where(DatabaseMappingItem.mapper_uid.in_(mapper_uids))
            .order_by(DatabaseMappingItem.hits.desc(), DatabaseMappingItem.uid)
        ).all()

    def get_mappers_for_root_attributes(
        self,
        session: Session,
        root_attribute_schema_uids: Iterable[UUID],
        include_mapper_uids: Iterable[UUID],
    ) -> Iterable[DatabaseMapper]:
        """The mappers of several root attribute schemas at once, see
        :py:meth:`get_mappers_for_root_attribute`."""
        schema_uids = list(root_attribute_schema_uids)
        mapper_uids = list(include_mapper_uids)
        if not schema_uids or not mapper_uids:
            return []
        return session.scalars(
            select(DatabaseMapper).where(
                DatabaseMapper.root_attribute_schema_uid.in_(schema_uids),
                DatabaseMapper.uid.in_(mapper_uids),
            )
        ).all()

    def get_literal_mapping_candidate(
        self, session: Session, mapper_uid: UUID, literal: str
    ) -> Row[str, int, UUID] | None:
        """Return the highest-hit mapping item whose expression matches
        `literal` exactly.

        An index seek on (mapper_uid, literal) rather than a scan. When more
        than one expression collapses to the same literal, returns the one
        with the most hits (ties broken by uid), matching the ordering
        `get_mapper_expressions` scans in.

        Parameters
        ----------
        session: Session
            Session to use.
        mapper_uid: UUID
            Mapper to look for the literal in.
        literal: str
            Exact-match literal to look up (see
            `DatabaseMappingItem.literal_key`).

        Returns
        -------
        Row[str, int, UUID] | None
            A narrow (expression, hits, uid) projection, not the full entity,
            since the caller never needs the (JSON-serialized) `attribute`
            payload — the winning expression is looked up again via
            `get_mapping_for_expression` once it is known. `None` if no
            mapping item in the mapper has this literal.
        """
        return session.execute(
            select(
                DatabaseMappingItem.expression,
                DatabaseMappingItem.hits,
                DatabaseMappingItem.uid,
            )
            .where(
                DatabaseMappingItem.mapper_uid == mapper_uid,
                DatabaseMappingItem.literal == literal,
            )
            .order_by(DatabaseMappingItem.hits.desc(), DatabaseMappingItem.uid)
            .limit(1)
        ).first()

    def get_regex_mapping_items(
        self, session: Session, mapper_uid: UUID
    ) -> Iterable[Row[str, int, UUID]]:
        """Return this mapper's genuinely regex-shaped mapping items.

        Mapping items with no exact literal (`DatabaseMappingItem.literal is
        None`), ordered by hit count so a caller combining these with
        `get_literal_mapping_candidate` can pick the overall winner by the
        same (hits desc, uid) ordering.

        Parameters
        ----------
        session: Session
            Session to use.
        mapper_uid: UUID
            Mapper to look for regex-shaped mapping items in.

        Returns
        -------
        Iterable[Row[str, int, UUID]]
            A narrow (expression, hits, uid) projection per item; see
            `get_literal_mapping_candidate` for why.
        """
        return session.execute(
            select(
                DatabaseMappingItem.expression,
                DatabaseMappingItem.hits,
                DatabaseMappingItem.uid,
            )
            .where(
                DatabaseMappingItem.mapper_uid == mapper_uid,
                DatabaseMappingItem.literal.is_(None),
            )
            .order_by(DatabaseMappingItem.hits.desc(), DatabaseMappingItem.uid)
        )

    def add_mapping(
        self,
        session: Session,
        mapper_uid: UUID,
        expression: str,
        attribute: AnyAttribute,
    ):
        return self._add_to_session(
            session,
            DatabaseMappingItem(mapper_uid, expression, attribute),
        )

    def get_mapping_for_value(
        self,
        session: Session,
        mapper: DatabaseMapper[AttributeType],
        mappable_value: str,
    ) -> DatabaseMappingItem[AttributeType] | None:
        for expression in self.get_mapper_expressions(session, mapper.uid):
            if re.match(expression, mappable_value) is not None:
                return self.get_mapping_for_expression(session, mapper.uid, expression)
        return None

    def get_mapper(
        self,
        session: Session,
        mapper: UUID | Mapper | DatabaseMapper,
    ) -> DatabaseMapper:
        if isinstance(mapper, UUID):
            return session.get_one(DatabaseMapper, mapper)
        if isinstance(mapper, Mapper):
            return session.get_one(DatabaseMapper, mapper.uid)
        return mapper

    def get_optional_mapper(
        self,
        session: Session,
        mapper: UUID | Mapper | DatabaseMapper,
    ) -> DatabaseMapper | None:
        if isinstance(mapper, UUID):
            return session.get(DatabaseMapper, mapper)
        if isinstance(mapper, Mapper):
            return session.get(DatabaseMapper, mapper.uid)
        return mapper

    def get_mapper_by_name(
        self,
        session: Session,
        name: str,
        family_uid: UUID | None,
    ) -> DatabaseMapper | None:
        """The mapper of a name in a family of root schemas, where names are
        unique."""
        return session.scalars(
            select(DatabaseMapper).filter_by(name=name, family_uid=family_uid)
        ).one_or_none()

    def count_schema_uids_by_root(
        self, session: Session
    ) -> Sequence[tuple[UUID, bool, UUID, int]]:
        """How many item and attribute rows there are of each schema uid, by
        the root schema of the project they belong to.

        Rows of (root schema uid, whether item rows, schema uid, count), in one
        query, for telling where what is stored no longer matches the root it
        is said to be on.
        """
        owners = self._owners_of_attributes()
        items = (
            select(
                DatabaseProject.root_schema_uid,
                true(),
                DatabaseItem.schema_uid,
                func.count(),
            )
            .join(
                DatabaseProject, DatabaseProject.dataset_uid == DatabaseItem.dataset_uid
            )
            .group_by(DatabaseProject.root_schema_uid, DatabaseItem.schema_uid)
        )
        attributes = (
            select(
                owners.c.root_schema_uid,
                false(),
                DatabaseAttribute.schema_uid,
                func.count(),
            )
            .join(owners, owners.c.attribute_uid == DatabaseAttribute.uid)
            .group_by(owners.c.root_schema_uid, DatabaseAttribute.schema_uid)
        )
        return [
            (root_schema_uid, bool(is_item), schema_uid, count)
            for root_schema_uid, is_item, schema_uid, count in session.execute(
                union_all(items, attributes)
            )
        ]

    def get_projects_of_attributes(
        self, session: Session, attribute_schema_uid: UUID
    ) -> dict[UUID, UUID]:
        """The project each attribute row of a schema belongs to, by attribute
        uid, in one query. An attribute of no project is left out."""
        owners = self._owners_of_attributes()
        return {
            attribute_uid: project_uid
            for attribute_uid, project_uid in session.execute(
                select(owners.c.attribute_uid, owners.c.project_uid)
                .join(
                    DatabaseAttribute, DatabaseAttribute.uid == owners.c.attribute_uid
                )
                .where(DatabaseAttribute.schema_uid == attribute_schema_uid)
            )
        }

    @staticmethod
    def _owners_of_attributes():
        """A subquery of every attribute row with the project it belongs to,
        through the item, project, or dataset it is of: (attribute_uid,
        project_uid, root_schema_uid)."""
        owners = union_all(
            select(
                DatabaseItem.uid.label("owner_uid"),
                DatabaseProject.uid.label("project_uid"),
                DatabaseProject.root_schema_uid.label("root_schema_uid"),
            ).join(
                DatabaseProject, DatabaseProject.dataset_uid == DatabaseItem.dataset_uid
            ),
            select(
                DatabaseProject.uid,
                DatabaseProject.uid,
                DatabaseProject.root_schema_uid,
            ),
            select(
                DatabaseProject.dataset_uid,
                DatabaseProject.uid,
                DatabaseProject.root_schema_uid,
            ),
        ).subquery()
        return (
            select(
                DatabaseAttribute.uid.label("attribute_uid"),
                owners.c.project_uid,
                owners.c.root_schema_uid,
            )
            .join(
                owners,
                owners.c.owner_uid
                == func.coalesce(
                    DatabaseAttribute.attribute_item_uid,
                    DatabaseAttribute.private_attribute_item_uid,
                    DatabaseAttribute.attribute_project_uid,
                    DatabaseAttribute.private_attribute_project_uid,
                    DatabaseAttribute.attribute_dataset_uid,
                    DatabaseAttribute.private_attribute_dataset_uid,
                ),
            )
            .subquery()
        )

    @staticmethod
    def has_stored_batches(session: Session, project: DatabaseProject) -> bool:
        """Tell whether a batch of a project has images stored, or is locked to
        have them stored.

        Parameters
        ----------
        session: Session
            The session to query in.
        project: DatabaseProject
            The project whose batches to look at.

        Returns
        -------
        bool
            Whether a batch is completed or locked, or has a stored image.
        """
        batches = select(DatabaseBatch.uid).where(
            DatabaseBatch.project_uid == project.uid
        )
        return bool(
            session.scalar(
                select(
                    or_(
                        batches.where(
                            DatabaseBatch.status.in_(
                                list(DatabaseService.STORED_BATCH_STATUSES)
                            )
                        ).exists(),
                        select(DatabaseImage.uid)
                        .where(
                            DatabaseImage.batch_uid.in_(batches),
                            DatabaseImage.status == ImageStatus.STORED,
                        )
                        .exists(),
                    )
                )
            )
        )

    @staticmethod
    def has_busy_batches(session: Session, project: DatabaseProject) -> bool:
        """Tell whether a task may be writing to a batch of a project.

        Parameters
        ----------
        session: Session
            The session to query in.
        project: DatabaseProject
            The project whose batches to look at.

        Returns
        -------
        bool
            Whether a batch is being searched or processed, has search items
            not yet searched, or has images being downloaded, processed, or
            stored.
        """
        batches = select(DatabaseBatch.uid).where(
            DatabaseBatch.project_uid == project.uid
        )
        return bool(
            session.scalar(
                select(
                    or_(
                        batches.where(
                            DatabaseBatch.status.in_(
                                list(DatabaseService.BUSY_BATCH_STATUSES)
                            )
                        ).exists(),
                        select(DatabaseMetadataSearchItem.uid)
                        .where(
                            DatabaseMetadataSearchItem.batch_uid.in_(batches),
                            DatabaseMetadataSearchItem.status
                            == MetadataImportStatus.NOT_STARTED,
                        )
                        .exists(),
                        select(DatabaseImage.uid)
                        .where(
                            DatabaseImage.batch_uid.in_(batches),
                            DatabaseImage.status.in_(
                                list(DatabaseService.IN_FLIGHT_IMAGE_STATUSES)
                            ),
                        )
                        .exists(),
                    )
                )
            )
        )

    def get_all_mappers(self, session: Session) -> Sequence[DatabaseMapper]:
        """Get every stored mapper."""
        return session.scalars(select(DatabaseMapper)).all()

    def get_mappers_without_family(self, session: Session) -> Sequence[DatabaseMapper]:
        """The mappers not yet given the family of their attribute."""
        return session.scalars(
            select(DatabaseMapper).where(DatabaseMapper.family_uid.is_(None))
        ).all()

    def get_mapper_for_schemas(
        self,
        session: Session,
        attribute_schema_uid: UUID,
        root_attribute_schema_uid: UUID,
    ) -> DatabaseMapper | None:
        """The mapper for a schema pair, which is what the table is unique on.
        Looking a mapper up by name alone misses one whose name has changed."""
        return session.scalars(
            select(DatabaseMapper).filter_by(
                attribute_schema_uid=attribute_schema_uid,
                root_attribute_schema_uid=root_attribute_schema_uid,
            )
        ).one_or_none()

    def get_mappers_for_root_attribute(
        self,
        session: Session,
        root_attribute_schema_uid: UUID,
        include_mapper_uids: Iterable[UUID],
    ):
        return session.scalars(
            select(DatabaseMapper)
            .filter_by(
                root_attribute_schema_uid=root_attribute_schema_uid,
            )
            .filter(
                DatabaseMapper.uid.in_(include_mapper_uids),
            )
        )

    def add_mapper(
        self,
        session: Session,
        name: str,
        attribute_schema_uid: UUID,
        root_attribute_schema_uid: UUID,
        family_uid: UUID | None = None,
    ):
        return self._add_to_session(
            session,
            DatabaseMapper(
                name=name,
                attribute_schema_uid=attribute_schema_uid,
                root_attribute_schema_uid=root_attribute_schema_uid,
                family_uid=family_uid,
            ),
        )

    def get_mapper_groups(
        self,
        session: Session,
        load_relations: bool = False,
    ) -> Iterable[DatabaseMapperGroup]:
        query = select(DatabaseMapperGroup)
        if load_relations:
            query = query.options(selectinload(DatabaseMapperGroup.mappers))
        return session.scalars(query)

    def get_mapper_group_by_name(
        self,
        session: Session,
        name: str,
    ):
        return session.scalars(
            select(DatabaseMapperGroup).filter_by(name=name)
        ).one_or_none()

    def get_mapper_group(
        self,
        session: Session,
        mapper_group: UUID | DatabaseMapperGroup,
    ) -> DatabaseMapperGroup:
        if isinstance(mapper_group, UUID):
            return session.get_one(DatabaseMapperGroup, mapper_group)
        return mapper_group

    def get_optional_mapper_group(
        self,
        session: Session,
        mapper_group: UUID | DatabaseMapperGroup,
    ) -> DatabaseMapperGroup | None:
        if isinstance(mapper_group, UUID):
            return session.get(DatabaseMapperGroup, mapper_group)
        return mapper_group

    def add_mapper_group(
        self, session: Session, name: str, default_enabled: bool
    ) -> DatabaseMapperGroup:
        return self._add_to_session(
            session,
            DatabaseMapperGroup(name=name, default_enabled=default_enabled),
        )

    def get_default_mapper_groups(
        self, session: Session
    ) -> Iterable[DatabaseMapperGroup]:
        return session.scalars(
            select(DatabaseMapperGroup).filter_by(default_enabled=True)
        )

    def get_tags(self, session: Session) -> Iterable[DatabaseTag]:
        """Get all tags from the database."""
        return session.scalars(select(DatabaseTag))

    def get_optional_tag(
        self, session: Session, tag: UUID | Tag | DatabaseTag
    ) -> DatabaseTag | None:
        if isinstance(tag, UUID):
            return session.get(DatabaseTag, tag)
        if isinstance(tag, Tag):
            return session.get(DatabaseTag, tag.uid)
        return tag

    def get_tag(self, session: Session, tag: UUID | Tag | DatabaseTag) -> DatabaseTag:
        if isinstance(tag, UUID):
            tag = session.get_one(DatabaseTag, tag)
        elif isinstance(tag, Tag):
            tag = session.get_one(DatabaseTag, tag.uid)
        return tag

    def add_tag(self, session: Session, tag: Tag) -> DatabaseTag:
        """Add a new tag to the database."""
        return self._add_to_session(
            session,
            DatabaseTag(
                name=tag.name,
                color=tag.color,
                description=tag.description,
                uid=tag.uid,
            ),
        )

    @classmethod
    def _query_sort_and_limit_items(
        cls,
        session: Session,
        select_type: type[DatabaseItem],
        schema: ItemSchema,
        dataset: UUID | Dataset | DatabaseDataset | None = None,
        batch: UUID | Batch | DatabaseBatch | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ):
        if isinstance(dataset, (Dataset, DatabaseDataset)):
            dataset = dataset.uid
        if isinstance(batch, (Batch, DatabaseBatch)):
            batch = batch.uid
        query = cls._items_query(
            select(select_type),
            dataset_uid=dataset,
            batch_uid=batch,
            schema=schema,
            identifier_filter=identifier_filter,
            pseudonym_mode=pseudonym_mode,
            attributes_filters=attributes_filters,
            tag_filter=tag_filter,
            relation_filters=relation_filters,
            status_filter=status_filter,
            selected=selected,
            validity=validity,
            pending_expression=pending_expression,
            review_status=review_status,
            uids=uids,
        )
        query = cls._sort_and_limit_item_query(
            query,
            schema,
            sorting,
            start,
            size,
            dataset_uid=dataset,
            batch_uid=batch,
            pending_expression=pending_expression,
        )
        if load_relations:
            query = query.options(*cls._loader_options_for(select_type))

        return session.scalars(query)

    @staticmethod
    def _loader_options_for(select_type: type[DatabaseItem]):
        """Eager-load every relationship that ``DatabaseItem.model`` reads.

        Use from list-returning queries whose callers will materialize
        ``.model`` for each row — otherwise default lazy loading gives
        N+1 (each row triggers a separate query per relationship).
        """
        if select_type is DatabaseSample:
            return [
                selectinload(DatabaseSample.attributes),
                selectinload(DatabaseSample.private_attributes),
                selectinload(DatabaseSample.children),
                selectinload(DatabaseSample.parents),
                selectinload(DatabaseSample.images),
                selectinload(DatabaseSample.observations),
                selectinload(DatabaseSample.tags),
            ]
        if select_type is DatabaseImage:
            return [
                selectinload(DatabaseImage.attributes),
                selectinload(DatabaseImage.private_attributes),
                selectinload(DatabaseImage.samples),
                selectinload(DatabaseImage.observations),
                selectinload(DatabaseImage.annotations),
                selectinload(DatabaseImage.files),
                selectinload(DatabaseImage.tags),
            ]
        if select_type is DatabaseAnnotation:
            return [
                selectinload(DatabaseAnnotation.attributes),
                selectinload(DatabaseAnnotation.private_attributes),
                selectinload(DatabaseAnnotation.image),
                selectinload(DatabaseAnnotation.observations),
                selectinload(DatabaseAnnotation.tags),
            ]
        if select_type is DatabaseObservation:
            return [
                selectinload(DatabaseObservation.attributes),
                selectinload(DatabaseObservation.private_attributes),
                selectinload(DatabaseObservation.image),
                selectinload(DatabaseObservation.sample),
                selectinload(DatabaseObservation.annotation),
                selectinload(DatabaseObservation.tags),
            ]
        return []

    @staticmethod
    def _effective_pseudonym():
        """SQL expression that returns the stored pseudonym or a stable
        fallback derived from the item UID (matching the frontend logic)."""
        return func.coalesce(
            DatabaseItem.pseudonym,
            func.concat(
                "ANON-",
                func.upper(func.substr(cast(DatabaseItem.uid, String), 1, 8)),
            ),
        )

    @staticmethod
    def _attribute_value_column(field: AttributeValueField) -> Mapped[str | None]:
        """Return the attribute column to filter or sort an attribute column on.

        Both columns are on the attribute table itself. Values stored per value
        type (original, updated, mapped) live on the joined sub-tables and would
        need the concrete attribute class to be resolved from the schema.
        """
        if field == AttributeValueField.MAPPABLE:
            return DatabaseAttribute.mappable_value
        return DatabaseAttribute.display_value

    @classmethod
    def _items_query(
        cls,
        query: Select,
        schema: ItemSchema,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attributes_filters: Sequence[AttributeFilter] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        pending_expression: ColumnElement[bool] | None = None,
        review_status: ReviewStatus | None = None,
        uids: Collection[UUID] | None = None,
    ) -> Select:

        query = query.filter_by(schema_uid=schema.uid)
        if dataset_uid is not None:
            query = query.filter_by(dataset_uid=dataset_uid)
        if batch_uid is not None:
            query = query.filter_by(batch_uid=batch_uid)
        if identifier_filter is not None:
            if pseudonym_mode:
                query = query.filter(
                    cls._effective_pseudonym().icontains(identifier_filter)
                )
            else:
                query = query.filter(
                    DatabaseItem.identifier.icontains(identifier_filter)
                )
        if attributes_filters is not None:
            query = cls._attribute_filters(query, attributes_filters)
        if tag_filter is not None:
            for tag in tag_filter:
                query = query.filter(DatabaseItem.tags.any(DatabaseTag.uid == tag))
        if relation_filters is not None:
            for relation_filter in relation_filters:
                query = cls._relation_filter(
                    query,
                    schema,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
        if status_filter is not None:
            query = query.filter(DatabaseImage.status.in_(status_filter))
        if selected is not None:
            query = query.filter_by(selected=selected)
        if validity is not None:
            query = cls._validity_filter(query, schema, validity, pending_expression)
        if review_status is not None:
            query = query.filter_by(review_status=review_status)
        if uids is not None:
            # Only these items, such as those of a group. Written into the
            # statement rather than bound one parameter each: a group can hold
            # more than a statement takes parameters, and unlike a lookup this
            # query is sorted and paged, so it cannot be split into several.
            query = query.filter(
                DatabaseItem.uid.in_(
                    bindparam(
                        "uids",
                        list(uids),
                        expanding=True,
                        literal_execute=True,
                        unique=True,
                    )
                )
            )
        return query

    @staticmethod
    def _valid_expression(schema: ItemSchema) -> ColumnElement[bool]:
        """Whether a row of the schema is valid, as its model says.

        An image a phase failed in is not valid whatever its columns say, so
        image rows are asked through `DatabaseImage.valid`. Queries for an
        image schema select `DatabaseImage`, which that expression is on. The
        class-level hybrids are SQL expressions, which the cast says.
        """
        if isinstance(schema, ImageSchema):
            return cast_type(ColumnElement[bool], DatabaseImage.valid)
        return cast_type(ColumnElement[bool], DatabaseItem.valid)

    @classmethod
    def _validity_filter(
        cls,
        query: Select,
        schema: ItemSchema,
        validity: ItemValidity,
        pending_expression: ColumnElement[bool] | None,
    ) -> Select:
        """Narrow the query to rows of one validity.

        Three answers out of the two the rows hold: what a row is short of is
        stored, and whether that is anyone's to see to yet is what the pending
        expression says. Without one --- an application that excuses nothing,
        or a schema it does not excuse --- nothing is pending and the other two
        are validity as it has always been asked.
        """
        valid = cls._valid_expression(schema)
        if validity is ItemValidity.VALID:
            return query.filter(valid)
        if validity is ItemValidity.PENDING:
            if pending_expression is None:
                # Nothing here can be waiting on anything, so nothing answers.
                # An empty page rather than the invalid rows, which are what
                # the other answer is for.
                return query.filter(false())
            return query.filter(pending_expression)
        if pending_expression is None:
            return query.filter(not_(valid))
        # Pending is a kind of not valid, so what is left of not valid is what
        # is not pending either.
        return query.filter(not_(valid), not_(pending_expression))

    @classmethod
    def _attribute_filters(
        cls, query: Select, attributes_filters: Sequence[AttributeFilter]
    ) -> Select:
        """Narrow the query by what was typed into the attribute columns.

        A column filtered by several terms wants the rows answering to any of
        them and to none of the excluded ones: listing two codes asks for
        either, and excluding one asks for neither it nor anything else
        excluded. Terms of different columns are read together, since each
        column is a question of its own and a row has to answer them all.
        """
        by_column: dict[tuple[str, AttributeValueField], list[AttributeFilter]] = {}
        for attribute_filter in attributes_filters:
            by_column.setdefault(
                (attribute_filter.tag, attribute_filter.field), []
            ).append(attribute_filter)
        for column_filters in by_column.values():
            wanted = [
                cls._attribute_match(attribute_filter)
                for attribute_filter in column_filters
                if not attribute_filter.negated
            ]
            if wanted:
                query = query.filter(or_(*wanted))
            for attribute_filter in column_filters:
                if attribute_filter.negated:
                    query = query.filter(~cls._attribute_match(attribute_filter))
        return query

    @classmethod
    def _attribute_match(cls, attribute_filter: AttributeFilter):
        """Whether the item carries this term, in either set of attributes."""
        match = and_(
            cls._attribute_value_column(attribute_filter.field).icontains(
                attribute_filter.value
            ),
            DatabaseAttribute.tag == attribute_filter.tag,
        )
        return or_(
            DatabaseItem.attributes.any(match),
            DatabaseItem.private_attributes.any(match),
        )

    @classmethod
    def _relation_filter(
        cls,
        query: Select,
        schema: ItemSchema,
        relation_filter: RelationFilter,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ):
        if isinstance(schema, SampleSchema):
            if relation_filter.relation_type == RelationFilterType.PARENT:
                return cls._many_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseSample,
                    counted_type=aliased(DatabaseSample),
                    table=DatabaseSample.sample_to_sample,
                    group_by=DatabaseSample.sample_to_sample.c.child_uid,
                    count_by=DatabaseSample.sample_to_sample.c.parent_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.CHILD:
                return cls._many_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseSample,
                    counted_type=aliased(DatabaseSample),
                    table=DatabaseSample.sample_to_sample,
                    group_by=DatabaseSample.sample_to_sample.c.parent_uid,
                    count_by=DatabaseSample.sample_to_sample.c.child_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseSample,
                    counted_type=DatabaseImage,
                    table=DatabaseImage.sample_to_image,
                    group_by=DatabaseImage.sample_to_image.c.image_uid,
                    count_by=DatabaseImage.sample_to_image.c.sample_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.OBSERVATION:
                return cls._one_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseSample,
                    counted_type=DatabaseObservation,
                    group_by=DatabaseObservation.sample_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )

        elif isinstance(schema, ImageSchema):
            if relation_filter.relation_type == RelationFilterType.SAMPLE:
                return cls._many_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseImage,
                    counted_type=DatabaseSample,
                    table=DatabaseImage.sample_to_image,
                    group_by=DatabaseImage.sample_to_image.c.image_uid,
                    count_by=DatabaseImage.sample_to_image.c.sample_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.OBSERVATION:
                return cls._one_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseImage,
                    counted_type=DatabaseObservation,
                    group_by=DatabaseObservation.image_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.ANNOTATION:
                return cls._one_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseImage,
                    counted_type=DatabaseAnnotation,
                    group_by=DatabaseAnnotation.image_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
        elif isinstance(schema, AnnotationSchema):
            if relation_filter.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_one_relation_filter(
                    query,
                    filtered_type=DatabaseAnnotation,
                    counted_type=DatabaseImage,
                    join_by=DatabaseAnnotation.image_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.OBSERVATION:
                return cls._one_to_many_relation_filter(
                    query,
                    filtered_type=DatabaseAnnotation,
                    counted_type=DatabaseObservation,
                    group_by=DatabaseObservation.annotation_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
        elif isinstance(schema, ObservationSchema):
            if relation_filter.relation_type == RelationFilterType.SAMPLE:
                return cls._many_to_one_relation_filter(
                    query,
                    filtered_type=DatabaseObservation,
                    counted_type=DatabaseSample,
                    join_by=DatabaseObservation.sample_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_one_relation_filter(
                    query,
                    filtered_type=DatabaseObservation,
                    counted_type=DatabaseImage,
                    join_by=DatabaseObservation.image_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_filter.relation_type == RelationFilterType.ANNOTATION:
                return cls._many_to_one_relation_filter(
                    query,
                    filtered_type=DatabaseObservation,
                    counted_type=DatabaseAnnotation,
                    join_by=DatabaseObservation.annotation_uid,
                    relation_filter=relation_filter,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )

        raise NotImplementedError(
            f"Got unknown relation filter type {relation_filter.relation_type} "
            f"for schema {schema.uid}."
        )

    @classmethod
    def _relation_sort_subquery(
        cls,
        query: Select,
        sort_query: Select,
        sorted_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        group_by: Column | InstrumentedAttribute,
        relation_sort: RelationSort,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ):
        subquery = cls._relation_subquery(
            sort_query,
            counted_type=counted_type,
            group_by=group_by,
            relation_schema_uid=relation_sort.relation_schema_uid,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        ).subquery()
        sort_by = func.coalesce(subquery.c.count, 0).label(
            f"{relation_sort.relation_schema_uid}_count"
        )
        return (
            query.add_columns(sort_by).outerjoin(
                subquery, sorted_type.uid == subquery.c.group_by
            ),
            sort_by,
        )

    @classmethod
    def _many_to_one_relation_sort(
        cls,
        query: Select,
        sorted_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        join_by: InstrumentedAttribute,
        relation_sort: RelationSort,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> tuple[Select, Label]:
        sort_query = select(
            sorted_type.uid.label("group_by"),
            func.count(counted_type.uid).label("count"),
        )
        return cls._relation_sort_subquery(
            query,
            sort_query,
            sorted_type=sorted_type,
            counted_type=counted_type,
            group_by=join_by,
            relation_sort=relation_sort,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _one_to_many_relation_sort(
        cls,
        query: Select,
        sorted_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        group_by: InstrumentedAttribute,
        relation_sort: RelationSort,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> tuple[Select, Label]:
        sort_query = select(
            group_by.label("group_by"), func.count(counted_type.uid).label("count")
        )
        return cls._relation_sort_subquery(
            query,
            sort_query,
            sorted_type=sorted_type,
            counted_type=counted_type,
            group_by=group_by,
            relation_sort=relation_sort,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _many_to_many_relation_sort(
        cls,
        query: Select,
        sorted_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        table: Table,
        group_by: Column,
        count_by: Column,
        relation_sort: RelationSort,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> tuple[Select, Label]:
        sort_query = select(
            group_by.label("group_by"), func.count(count_by).label("count")
        ).select_from(table.join(counted_type, count_by == counted_type.uid))
        return cls._relation_sort_subquery(
            query,
            sort_query,
            sorted_type=sorted_type,
            counted_type=counted_type,
            group_by=group_by,
            relation_sort=relation_sort,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _many_to_many_relation_filter(
        cls,
        query: Select,
        filtered_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        table: Table,
        group_by: Column,
        count_by: Column,
        relation_filter: RelationFilter,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> Select:
        filter_query = select(group_by).select_from(
            table.join(counted_type, count_by == counted_type.uid)
        )
        return cls._relation_filter_subquery(
            query,
            filter_query,
            filtered_type=filtered_type,
            counted_type=counted_type,
            group_by=group_by,
            count_by=count_by,
            relation_filter=relation_filter,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _one_to_many_relation_filter(
        cls,
        query: Select,
        filtered_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        group_by: InstrumentedAttribute,
        relation_filter: RelationFilter,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> Select:
        filter_query = select(group_by).join(
            counted_type, filtered_type.uid == group_by
        )
        return cls._relation_filter_subquery(
            query,
            filter_query,
            filtered_type=filtered_type,
            counted_type=counted_type,
            group_by=group_by,
            count_by=counted_type.uid,
            relation_filter=relation_filter,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _many_to_one_relation_filter(
        cls,
        query: Select,
        filtered_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        join_by: InstrumentedAttribute,
        relation_filter: RelationFilter,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> Select:
        filter_query = select(filtered_type.uid).join(
            counted_type, counted_type.uid == join_by
        )
        return cls._relation_filter_subquery(
            query,
            filter_query,
            filtered_type=filtered_type,
            counted_type=counted_type,
            group_by=filtered_type.uid,
            count_by=counted_type.uid,
            relation_filter=relation_filter,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )

    @classmethod
    def _relation_filter_subquery(
        cls,
        query: Select,
        filter_query: Select,
        filtered_type: type[DatabaseItem],
        counted_type: type[DatabaseItem],
        group_by: Column | InstrumentedAttribute,
        count_by: Column | InstrumentedAttribute,
        relation_filter: RelationFilter,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ):
        filter_query = cls._relation_subquery(
            filter_query,
            counted_type,
            group_by,
            relation_filter.relation_schema_uid,
            dataset_uid=dataset_uid,
            batch_uid=batch_uid,
        )
        if relation_filter.max_count:
            filter_query = filter_query.having(
                func.count(count_by) <= relation_filter.max_count
            )
        if relation_filter.min_count:
            filter_query = filter_query.having(
                func.count(count_by) >= relation_filter.min_count
            )
        return query.filter(filtered_type.uid.in_(filter_query))

    @staticmethod
    def _relation_subquery(
        query: Select,
        counted_type: type[DatabaseItem],
        group_by: Column | InstrumentedAttribute,
        relation_schema_uid: UUID,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ):
        query = query.filter(
            counted_type.schema_uid == relation_schema_uid,
            counted_type.selected.is_(True),
        )
        query = query.group_by(group_by)
        if dataset_uid is not None:
            query = query.filter(counted_type.dataset_uid == dataset_uid)
        if batch_uid is not None:
            query = query.filter(counted_type.batch_uid == batch_uid)
        return query

    @classmethod
    def _sort_and_limit_item_query(
        cls,
        query: Select,
        schema: ItemSchema,
        sorting: Iterable[ColumnSort] | None = None,
        start: int | None = None,
        size: int | None = None,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
        pending_expression: ColumnElement[bool] | None = None,
    ):
        if sorting is not None:
            for sort in sorting:
                if sort.sort_type == SortType.IDENTIFIER:
                    sort_by = DatabaseItem.identifier
                elif sort.sort_type == SortType.PSEUDONYM:
                    sort_by = cls._effective_pseudonym()
                elif sort.sort_type == SortType.VALID:
                    # The three the column is drawn with, in the order a
                    # curator wants them: what is theirs to see to first, then
                    # what is only waiting, then what is done.
                    valid = cls._valid_expression(schema)
                    sort_by = (
                        valid
                        if pending_expression is None
                        else case((valid, 2), (pending_expression, 1), else_=0)
                    )
                elif sort.sort_type == SortType.STATUS:
                    sort_by = DatabaseImage.status
                elif sort.sort_type == SortType.MESSAGE:
                    sort_by = DatabaseImage.status_message
                elif isinstance(sort, AttributeSort):
                    sort_by = cls._attribute_value_column(sort.field)
                    query = query.join(
                        DatabaseAttribute,
                        or_(
                            DatabaseAttribute.attribute_item_uid == DatabaseItem.uid,
                            DatabaseAttribute.private_attribute_item_uid
                            == DatabaseItem.uid,
                        ),
                    ).where(DatabaseAttribute.tag == sort.column)
                elif isinstance(sort, RelationSort):
                    query, sort_by = cls._relation_sort(
                        query,
                        schema,
                        sort,
                        dataset_uid=dataset_uid,
                        batch_uid=batch_uid,
                    )
                else:
                    raise NotImplementedError(
                        f"Got unknown sort type {sort.sort_type}."
                    )

                if sort.descending:
                    sort_by = sort_by.desc()
                query = query.order_by(sort_by)
            query = query.order_by(DatabaseItem.uid)

        if start is not None:
            query = query.offset(start)
        if size is not None:
            query = query.limit(size)
        return query

    @classmethod
    def _relation_sort(
        cls,
        query: Select,
        schema: ItemSchema,
        relation_sort: RelationSort,
        dataset_uid: UUID | None = None,
        batch_uid: UUID | None = None,
    ) -> tuple[Select, Label]:
        if isinstance(schema, SampleSchema):
            if relation_sort.relation_type == RelationFilterType.PARENT:
                return cls._many_to_many_relation_sort(
                    query,
                    DatabaseSample,
                    aliased(DatabaseSample),
                    DatabaseSample.sample_to_sample,
                    DatabaseSample.sample_to_sample.c.child_uid,
                    DatabaseSample.sample_to_sample.c.parent_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.CHILD:
                return cls._many_to_many_relation_sort(
                    query,
                    DatabaseSample,
                    aliased(DatabaseSample),
                    DatabaseSample.sample_to_sample,
                    DatabaseSample.sample_to_sample.c.parent_uid,
                    DatabaseSample.sample_to_sample.c.child_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_many_relation_sort(
                    query,
                    DatabaseSample,
                    DatabaseImage,
                    DatabaseImage.sample_to_image,
                    DatabaseImage.sample_to_image.c.image_uid,
                    DatabaseImage.sample_to_image.c.sample_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.OBSERVATION:
                return cls._one_to_many_relation_sort(
                    query,
                    DatabaseSample,
                    DatabaseObservation,
                    DatabaseObservation.sample_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )

        elif isinstance(schema, ImageSchema):
            if relation_sort.relation_type == RelationFilterType.SAMPLE:
                return cls._many_to_many_relation_sort(
                    query,
                    DatabaseImage,
                    DatabaseSample,
                    DatabaseImage.sample_to_image,
                    DatabaseImage.sample_to_image.c.image_uid,
                    DatabaseImage.sample_to_image.c.sample_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.OBSERVATION:
                return cls._one_to_many_relation_sort(
                    query,
                    DatabaseImage,
                    DatabaseObservation,
                    DatabaseObservation.image_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.ANNOTATION:
                return cls._one_to_many_relation_sort(
                    query,
                    DatabaseImage,
                    DatabaseAnnotation,
                    DatabaseAnnotation.image_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
        elif isinstance(schema, AnnotationSchema):
            if relation_sort.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_one_relation_sort(
                    query,
                    DatabaseAnnotation,
                    DatabaseImage,
                    DatabaseAnnotation.image_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.OBSERVATION:
                return cls._many_to_one_relation_sort(
                    query,
                    DatabaseAnnotation,
                    DatabaseObservation,
                    DatabaseObservation.annotation_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
        elif isinstance(schema, ObservationSchema):
            if relation_sort.relation_type == RelationFilterType.SAMPLE:
                return cls._many_to_one_relation_sort(
                    query,
                    DatabaseObservation,
                    DatabaseSample,
                    DatabaseObservation.sample_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.IMAGE:
                return cls._many_to_one_relation_sort(
                    query,
                    DatabaseObservation,
                    DatabaseImage,
                    DatabaseObservation.image_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )
            if relation_sort.relation_type == RelationFilterType.ANNOTATION:
                return cls._many_to_one_relation_sort(
                    query,
                    DatabaseObservation,
                    DatabaseAnnotation,
                    DatabaseObservation.annotation_uid,
                    relation_sort,
                    dataset_uid=dataset_uid,
                    batch_uid=batch_uid,
                )

        raise NotImplementedError(
            f"Got unknown relation sort type {relation_sort.relation_type} "
            f"for schema {schema.uid}."
        )

    def _add_to_session(self, session: Session, item: DatabaseEntity) -> DatabaseEntity:
        session.add(item)
        return item
