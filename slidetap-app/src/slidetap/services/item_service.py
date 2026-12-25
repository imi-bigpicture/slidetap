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

"""Service for accessing items."""

import logging
import re
import uuid
from collections import deque
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from slidetap.database import (
    DatabaseAnnotation,
    DatabaseAttribute,
    DatabaseBatch,
    DatabaseImage,
    DatabaseItem,
    DatabaseObservation,
    DatabaseSample,
)
from slidetap.database.mapper import DatabaseMapper
from slidetap.external_interfaces import (
    ItemNamingFactoryInterface,
    PseudonymFactoryInterface,
)
from slidetap.model import (
    Annotation,
    AnnotationSchema,
    AnyAttribute,
    AnyItem,
    AttributeFilter,
    AttributeValueLayout,
    Batch,
    BatchStatus,
    ColumnSort,
    GroupedImage,
    Image,
    ImageAttributeLayout,
    ImageFormat,
    ImageGroup,
    ImageSchema,
    ImagesLayout,
    ImageStatus,
    Item,
    ItemIdentity,
    ItemNeighbours,
    ItemSchema,
    ItemValidity,
    Mapper,
    MetadataSearchResult,
    NewChildSuggestion,
    NotAllowedActionError,
    NotFoundError,
    Observation,
    ObservationSchema,
    ReviewStatus,
    RootSchemaIndex,
    Sample,
    SampleSchema,
)
from slidetap.model.hierarchy import HierarchyNode
from slidetap.model.item_select import (
    ConflictedSearchResult,
    DeletedItemInOtherBatch,
    ItemBulkSelect,
    ItemSelect,
    ItemSelectResult,
    RestoreDeletedDependencies,
    SelectionChange,
    SelectionTree,
    SelectionTreeNode,
)
from slidetap.model.private_attribute_summary import (
    PrivateAttributeKind,
    PrivateAttributeSummary,
)
from slidetap.model.schema.hierarchy_layout import (
    HierarchyLevelLayout,
    SampleForImageLayout,
)
from slidetap.model.table import RelationFilter
from slidetap.services.attribute_service import AttributeService
from slidetap.services.database_service import DatabaseService
from slidetap.services.mapper_service import MapperCache, MapperService
from slidetap.services.review_service import ReviewService
from slidetap.services.schema_service import SchemaService
from slidetap.services.selection_cascade import (
    FULL_SCOPE,
    CascadeOutcome,
    CascadeScope,
    CascadeStep,
    SelectionCascade,
)
from slidetap.services.tag_service import TagService
from slidetap.services.validation_service import ValidationService


@dataclass
class Conflict:
    """A search result of a batch whose items depend on items deleted in other
    batches."""

    identifier: str
    """The search result as it was searched for, or the item's identifier."""
    item: DatabaseItem
    """The item the search found for it."""
    depends_on: list[DatabaseItem]
    """The deleted items its items depend on."""
    search_result: bool = True
    """Whether it is a search result, or an item of the batch under none of
    the search results in conflict, such as one left in the project when the
    search result that brought it was deleted in Curate."""


@dataclass
class AddUnit:
    """What the items of one search result share while they are being added.

    A result is added as a unit rather than as a run of items that happen to
    arrive together: what its items need looked up is looked up once for all of
    them, what it creates is kept so that a relation resolves without asking
    the database, and the mapper reads its attributes share are made once.

    The point of all of it is that nothing queries between one item and the
    next. A query flushes what is waiting to be written, and a flush per item
    is a statement per row -- so the unit holding its own answers is what lets
    one flush cover the result and its rows go out in batches.
    """

    existing_items: dict[tuple[UUID, UUID, str], DatabaseItem] = field(
        default_factory=dict
    )
    """Items already stored, by dataset, schema and identifier. Added to as the
    unit stores more, so an item a result carries twice dedupes to the row the
    first of them created rather than being stored again."""

    existing_attributes: dict[UUID, DatabaseAttribute] = field(default_factory=dict)
    """Attributes already stored when the unit began, by uid. Not added to as
    it stores more, unlike the items: see
    :py:meth:`AttributeService.create_or_update_attributes`."""

    existing_private_attributes: dict[UUID, DatabaseAttribute] = field(
        default_factory=dict
    )
    """The same for private attributes, kept apart from the others. The two are
    separate namespaces -- a tag is looked up in a different part of the schema
    depending on which it is -- so one map covering both would let an attribute
    stored as one be handed back as the other."""

    existing_pseudonyms: dict[tuple[UUID, UUID, str], DatabaseItem] = field(
        default_factory=dict
    )
    """Items already holding a pseudonym one of the unit's items carries, by
    dataset, schema and pseudonym. Added to as the unit stores more, so two of
    its own items sharing one collide too."""

    created: dict[UUID, DatabaseItem] = field(default_factory=dict)
    """What the unit has created, by uid, for its later items' relations to
    resolve against instead of reading them back out of the database."""

    mapper_cache: MapperCache = field(default_factory=MapperCache)
    """Mapper reads shared by every attribute the unit maps."""


class ItemService:
    """Item service should be used to interface with items"""

    PSEUDONYM_MINT_ATTEMPTS = 10
    """How many times a pseudonym already in use is minted again before the
    factory is taken to be minting from something other than chance."""

    def __init__(
        self,
        attribute_service: AttributeService,
        tag_service: TagService,
        mapper_service: MapperService,
        schema_service: SchemaService,
        validation_service: ValidationService,
        database_service: DatabaseService,
        review_service: ReviewService,
        pseudonym_factory: PseudonymFactoryInterface | None = None,
        item_naming_factory: ItemNamingFactoryInterface | None = None,
    ) -> None:
        self._attribute_service = attribute_service
        self._tag_service = tag_service
        self._mapper_service = mapper_service
        self._schema_service = schema_service
        self._validation_service = validation_service
        self._database_service = database_service
        self._review_service = review_service
        self._pseudonym_factory = pseudonym_factory
        self._item_naming_factory = item_naming_factory
        self._selection_cascade = SelectionCascade(validation_service)
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def get(self, item_uid: UUID) -> AnyItem:
        with self._database_service.get_session() as session:
            return self._database_service.get_item(session, item_uid).model

    def get_optional(self, item_uid: UUID) -> AnyItem | None:
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_item(session, item_uid)
            return item.model if item is not None else None

    def get_sample(self, item_uid: UUID) -> Sample:
        with self._database_service.get_session() as session:
            return self._database_service.get_sample(session, item_uid).model

    def get_optional_sample(self, item_uid: UUID) -> Sample | None:
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_sample(session, item_uid)
            return item.model if item is not None else None

    def get_image(self, item_uid: UUID) -> Image:
        with self._database_service.get_session() as session:
            return self._database_service.get_image(session, item_uid).model

    def get_optional_image(self, item_uid: UUID) -> Image | None:
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_image(session, item_uid)
            return item.model if item is not None else None

    def get_annotation(self, item_uid: UUID) -> Annotation:
        with self._database_service.get_session() as session:
            return self._database_service.get_annotation(session, item_uid).model

    def get_optional_annotation(self, item_uid: UUID) -> Annotation | None:
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_annotation(session, item_uid)
            return item.model if item is not None else None

    def get_observation(self, item_uid: UUID) -> Observation:
        with self._database_service.get_session() as session:
            return self._database_service.get_observation(session, item_uid).model

    def get_optional_observation(self, item_uid: UUID) -> Observation | None:
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_observation(session, item_uid)
            return item.model if item is not None else None

    def get_images_for_item(
        self,
        item_uid: UUID,
        group_by_schema_uid: UUID | None = None,
        images_layout_uid: UUID | None = None,
    ) -> list[ImageGroup]:
        """The images under an item, gathered under what they were made from.

        The layout, of the root of the item's project, says what to gather them
        by and what to show beside each group and each image; without one they
        carry their identifiers alone. The grouping given is what the reader
        picked, rather than what the layout says.

        Raises
        ------
        NotFoundError
            If there is no item of the uid, or its root no images layout of the
            uid.
        ValueError
            If neither a grouping nor a layout is given.
        """
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_item(session, item_uid)
            if item is None:
                raise NotFoundError(f"Item {item_uid} not found")
            layout = None
            if images_layout_uid is not None:
                layout = self._schema_service.root_of(item, session).get_images_layout(
                    images_layout_uid
                )
                if layout is None:
                    raise NotFoundError(f"Images layout {images_layout_uid} not found")
            grouping = group_by_schema_uid or (
                layout.group_by_schema_uid if layout is not None else None
            )
            if grouping is None:
                raise ValueError("Images can only be gathered by a schema or a layout")
            image_schema_uids = layout.image_schema_uids if layout is not None else []
            # One kind of image or all of them: a layout naming several is not
            # something any application does yet.
            image_schema_uid = (
                image_schema_uids[0] if len(image_schema_uids) == 1 else None
            )
            return [
                self._image_group(group, images, layout)
                for group, images in self._group_images(
                    session, item, grouping, image_schema_uid
                )
            ]

    def _group_images(
        self,
        session: Session,
        item: DatabaseItem,
        group_by_schema_uid: UUID,
        image_schema_uid: UUID | None,
    ) -> list[tuple[DatabaseItem, list[DatabaseImage]]]:
        """What each group stands for, and the images gathered under it."""
        group_by_schema = self._schema_service.root_of(item, session).get_item(
            group_by_schema_uid
        )

        def images_under(sample: DatabaseSample) -> list[DatabaseImage]:
            return list(
                self._database_service.get_sample_images(
                    session, sample, image_schema_uid, recursive=True
                )
            )

        def image_of(image: DatabaseImage | None) -> list[DatabaseImage]:
            """The image where it is one of the kinds asked for, if any."""
            if image is None or (
                image_schema_uid is not None and image.schema_uid != image_schema_uid
            ):
                return []
            return [image]

        if isinstance(item, DatabaseSample):
            if group_by_schema_uid == item.schema_uid:
                return [(item, images_under(item))]
            if isinstance(group_by_schema, SampleSchema):
                return [
                    (group, images_under(group))
                    for group in self._database_service.get_sample_children(
                        session, item, group_by_schema_uid, recursive=True
                    )
                ]
            if isinstance(group_by_schema, ImageSchema):
                return [
                    (image, [image])
                    for image in self._database_service.get_sample_images(
                        session, item, group_by_schema_uid, recursive=True
                    )
                ]

        if isinstance(item, DatabaseImage):
            if group_by_schema_uid != item.schema_uid:
                raise TypeError(
                    f"Cannot group by {group_by_schema} for image {item.uid}."
                )
            return [(item, [item])]

        if isinstance(item, DatabaseAnnotation):
            if group_by_schema_uid == item.schema_uid:
                return [(item, image_of(item.image))]
            if isinstance(group_by_schema, ImageSchema):
                images = image_of(item.image)
                return [(image, [image]) for image in images]

        if isinstance(item, DatabaseObservation):
            if group_by_schema_uid == item.schema_uid:
                return [
                    (
                        item,
                        list(
                            self._database_service.get_observation_images(
                                session, item, image_schema_uid, recursive=True
                            )
                        ),
                    )
                ]
            if isinstance(group_by_schema, ImageSchema):
                images = image_of(item.image)
                return [(image, [image]) for image in images]
            if isinstance(group_by_schema, SampleSchema):
                return [
                    (group, images_under(group))
                    for group in self._database_service.get_observation_samples(
                        session, item, group_by_schema_uid, recursive=True
                    )
                ]
            if isinstance(group_by_schema, AnnotationSchema):
                images = image_of(
                    item.annotation.image if item.annotation is not None else None
                )
                return [(image, [image]) for image in images]

        raise ValueError(
            f"Cannot get images for item {item.uid} with schema {group_by_schema_uid}."
        )

    def _image_group(
        self,
        group: DatabaseItem,
        images: list[DatabaseImage],
        layout: ImagesLayout | None,
    ) -> ImageGroup:
        return ImageGroup(
            identifier=group.identifier,
            name=group.name,
            schema_uid=group.schema_uid,
            label=self._group_label(
                group, layout.group_name_schema_uids if layout is not None else []
            ),
            attributes=self._attributes_in_order(
                group, layout.group_attributes if layout is not None else []
            ),
            images=[
                GroupedImage(
                    image=image.model,
                    attributes=self._image_attributes(
                        image, layout.image_attributes if layout is not None else []
                    ),
                )
                for image in images
            ],
        )

    def _group_label(self, group: DatabaseItem, named_by: Sequence[UUID]) -> str:
        """What to call a group: the items the layout names, or its identifier.

        By name where an item has one, since that is what tells it from its
        siblings — a block is "A", and which specimen it was cut from is what
        the layout asks for beside it.
        """
        if not named_by:
            return group.identifier
        parts: list[str] = []
        for schema_uid in named_by:
            source = (
                group
                if group.schema_uid == schema_uid
                else self._database_service.get_ancestor(group, {schema_uid})
            )
            if source is not None:
                parts.append(source.name or source.identifier)
        return " ".join(parts) if parts else group.identifier

    def _image_attributes(
        self,
        image: DatabaseImage,
        wanted: Sequence[ImageAttributeLayout],
    ) -> dict[str, AnyAttribute]:
        """What to show with an image, read from it or from what it hangs under.

        A stain is recorded on the slide rather than on the picture of it, so an
        attribute may name the kind of item to read it from.
        """
        attributes: dict[str, AnyAttribute] = {}
        for attribute in wanted:
            source: DatabaseItem | None = image
            if attribute.schema_uid is not None:
                source = self._database_service.get_ancestor(
                    image, {attribute.schema_uid}
                )
            if source is None:
                continue
            attributes.update(self._attributes_in_order(source, [attribute]))
        return attributes

    @staticmethod
    def _attributes_in_order(
        item: DatabaseItem, wanted: Sequence[AttributeValueLayout]
    ) -> dict[str, AnyAttribute]:
        """The attributes asked for, in the order they were asked for."""
        by_tag = {attribute.tag: attribute for attribute in item.attributes}
        return {
            attribute.tag: by_tag[attribute.tag].model
            for attribute in wanted
            if attribute.tag in by_tag
        }

    def select(self, item_uid: UUID, value: ItemSelect) -> ItemSelectResult | None:
        """Put an item into the project or take it out, with what follows it
        as far as ``value`` lets the cascade reach.

        A dry run works the change out in full, reports it, and rolls it back,
        so what it reports is what the same request would do.
        """
        with self._database_service.get_session(commit=not value.dry_run) as session:
            item = self._database_service.get_optional_item(session, item_uid)
            if item is None:
                return None
            self._schema_service.assert_can_change(item, session)
            if item.locked:
                # What a locked batch holds is what its bundle holds, so taking
                # something out of the project is not one of the things left to
                # decide about it.
                raise NotAllowedActionError(
                    f"Cannot change whether {item.identifier} is in the project: "
                    f"its batch is locked."
                )
            scope = CascadeScope(
                up=value.cascade_up,
                down=value.cascade_down,
                skip_schemas=frozenset(value.skip_schemas),
                override_curation=value.override_curation,
            )
            outcome = self._select_item(item, value.select, session, scope)
            if value.dry_run:
                result = self._selection_result(outcome, True, session)
                session.rollback()
                return result
            touched = {step.item.uid: step.item for step in outcome.steps}
            item.comment = value.comment
            tags = set(
                self._database_service.get_tag(session, tag) for tag in value.tags or []
            )

            if value.additive_tags:
                item.tags = item.tags.union(tags)
            else:
                item.tags = tags
            touched.setdefault(item.uid, item)
            self._validate_touched(touched.values(), session, outcome.valid_before)
            return self._selection_result(outcome, False, session)

    def select_many(self, value: ItemBulkSelect) -> ItemSelectResult | None:
        """Put items into the project or take them out with exactly the other
        items chosen for them, and nothing else.

        Refused, with nothing changed, if anything that would change is in a
        locked batch. A dry run works the change out in full, reports it, and
        rolls it back.
        """
        with self._database_service.get_session(commit=not value.dry_run) as session:
            named = self._named_for_selection(value.item_uids, session)
            if named is None:
                return None
            for item in named:
                self._schema_service.assert_can_change(item, session)
            chosen = self._chosen_for_selection(named, value.items, session)
            if chosen is None:
                return None
            outcome = self._selection_cascade.apply(
                named, value.select, chosen, session
            )
            self._refuse_locked(outcome, value.select, named)
            if value.dry_run:
                result = self._selection_result(outcome, True, session)
                session.rollback()
                return result
            tags = set(
                self._database_service.get_tag(session, tag) for tag in value.tags or []
            )
            for item in named:
                item.comment = value.comment
                item.tags = item.tags.union(tags) if value.additive_tags else tags
            touched = {step.item.uid: step.item for step in outcome.steps}
            touched.update({item.uid: item for item in named})
            self._validate_touched(touched.values(), session, outcome.valid_before)
            return self._selection_result(outcome, False, session)

    def conflicts(self, batch_uid: UUID) -> list[ConflictedSearchResult]:
        """Search results of the batch whose items depend on items deleted in
        other batches, directly or through other items.

        A search finds an item it already has by identifier and puts what it
        finds under it, also when the item was deleted in the batch that first
        found it. What is deleted only because its batch is locked is left
        out, since nothing can be decided about it.

        Parameters
        ----------
        batch_uid: UUID
            Batch whose search results are looked at.

        Returns
        -------
        list[ConflictedSearchResult]
            The search results, each with the deleted items it depends on, the
            batch each is in, and whether it is frozen.
        """
        with self._database_service.get_session() as session:
            batch = self._database_service.get_batch(session, batch_uid)
            return [
                ConflictedSearchResult(
                    identifier=conflict.identifier,
                    item_uid=conflict.item.uid,
                    search_result=conflict.search_result,
                    depends_on=[
                        DeletedItemInOtherBatch(
                            uid=item.uid,
                            identifier=item.identifier,
                            pseudonym=item.pseudonym,
                            schema_uid=item.schema_uid,
                            item_value_type=item.item_value_type,
                            batch_uid=item.batch_uid,
                            batch_name=item.batch.name,
                            frozen=item.frozen,
                            moves_when_restored=self._moves_when_restored(item),
                        )
                        for item in conflict.depends_on
                    ],
                )
                for conflict in self._conflicts(batch, session)
            ]

    def restore_deleted_dependencies(
        self, batch_uid: UUID, value: RestoreDeletedDependencies
    ) -> ItemSelectResult:
        """Restore the deleted items that search results of the batch in
        conflict depend on, with the items that depend on them.

        An item is moved into this batch when nothing in the project in its
        own batch depends on it, as it is then in the project only for this
        batch. A frozen item can not be restored in the batch it is frozen in,
        so it is always moved, unfrozen and unlocked, and curated with this
        batch. Any other item stays in its own batch, which still depends on
        it. Restoring them resolves every search result that depends on them,
        not only those named.

        Only search results :py:meth:`conflicts` lists, and only before the
        batch starts processing images.

        Parameters
        ----------
        batch_uid: UUID
            Batch the search results are of.
        value: RestoreDeletedDependencies
            The search results' items.

        Returns
        -------
        ItemSelectResult
            What restoring changed, or would change for a dry run, and what it
            left deleted.
        """
        with self._database_service.get_session(commit=not value.dry_run) as session:
            batch = self._database_service.get_batch(session, batch_uid)
            self._schema_service.assert_can_change(batch, session)
            depended_on = self._deleted_dependencies_of(batch, value.item_uids, session)
            # Decided for all before any is moved or restored, as both change
            # what depends on what in which batch.
            to_move = [item for item in depended_on if self._moves_when_restored(item)]
            for item in to_move:
                self._move_into(item, batch)
            outcome = self._restore_all(depended_on, session)
            if value.dry_run:
                result = self._selection_result(outcome, True, session)
                session.rollback()
                return result
            touched = {item.uid: item for item in depended_on}
            touched.update({step.item.uid: step.item for step in outcome.steps})
            self._validate_touched(touched.values(), session, outcome.valid_before)
            return self._selection_result(outcome, False, session)

    def _deleted_dependencies_of(
        self, batch: DatabaseBatch, item_uids: Sequence[UUID], session: Session
    ) -> list[DatabaseItem]:
        """The deleted items that the named search results of ``batch`` in
        conflict depend on, each once.

        Parameters
        ----------
        batch: DatabaseBatch
            Batch the search results are of.
        item_uids: Sequence[UUID]
            The search results' items.
        session: Session
            Session to look in.

        Returns
        -------
        list[DatabaseItem]
            The deleted items.

        Raises
        ------
        NotAllowedActionError
            If the batch has started processing images, or an item is not one
            of a search result in conflict.
        """
        if batch.status != BatchStatus.METADATA_SEARCH_COMPLETE:
            raise NotAllowedActionError(
                f"Cannot restore what search results of batch {batch.name} depend "
                "on: it has started processing images."
            )
        conflicts = {
            conflict.item.uid: conflict for conflict in self._conflicts(batch, session)
        }
        not_listed = [
            str(item_uid) for item_uid in item_uids if item_uid not in conflicts
        ]
        if not_listed:
            raise NotAllowedActionError(
                f"Cannot restore what {', '.join(not_listed)} in batch {batch.name} "
                "depend on: not search results of it in conflict."
            )
        depended_on = {
            item.uid: item
            for item_uid in item_uids
            for item in conflicts[item_uid].depends_on
        }
        return list(depended_on.values())

    def _move_into(self, item: DatabaseItem, batch: DatabaseBatch) -> None:
        """Move a deleted item another batch depends on into ``batch``,
        unfrozen and unlocked, to be restored and curated with it."""
        self._logger.info(
            f"Moving item {item.uid} {'frozen ' if item.frozen else ''}"
            f"in batch {item.batch_uid} into batch {batch.uid}."
        )
        item.batch_uid = batch.uid
        self._database_service.unfreeze_item(item)

    def _restore_all(
        self, items: Sequence[DatabaseItem], session: Session
    ) -> CascadeOutcome:
        """Restore each of ``items`` not already restored by an earlier one's
        cascade, with what follows it.

        Parameters
        ----------
        items: Sequence[DatabaseItem]
            The items to restore.
        session: Session
            Session to use.

        Returns
        -------
        CascadeOutcome
            What every cascade changed, and what they left out.
        """
        steps: list[CascadeStep] = []
        kept_out: dict[UUID, CascadeStep] = {}
        valid_before: dict[UUID, bool] = {}
        for item in items:
            if item.selected:
                continue
            item_outcome = self._select_item(item, True, session)
            steps.extend(item_outcome.steps)
            for step in item_outcome.kept_out:
                kept_out.setdefault(step.item.uid, step)
            for uid, valid in item_outcome.valid_before.items():
                valid_before.setdefault(uid, valid)
        return CascadeOutcome(
            steps=steps,
            # One kept out of an earlier item's cascade can be restored after it.
            kept_out=[step for step in kept_out.values() if not step.item.selected],
            valid_before=valid_before,
        )

    def _conflicts(self, batch: DatabaseBatch, session: Session) -> list[Conflict]:
        """The search results of ``batch`` whose items in the project depend
        on items deleted in other batches, by what they were searched for.

        An item of the batch that depends on deleted items that no search
        result depends on is listed on its own, the highest such item for
        what is under it, so that every deleted item depended on is listed."""
        deleted = sorted(
            self._database_service.get_deleted_items_depended_on(
                session,
                batch,
                self._schema_service.root_of(batch.project, session).items.values(),
            ),
            key=lambda item: (str(item.schema_uid), item.identifier),
        )
        search_items = self._database_service.get_metadata_search_items_in_batch(
            session, batch.uid
        )
        searched_for = {
            search_item.item_uid: search_item.identifier
            for search_item in search_items
            if search_item.item_uid is not None
        }
        dependents: dict[UUID, DatabaseItem] = {}
        depends_on: dict[UUID, list[DatabaseItem]] = {}
        for item in deleted:
            for below in self._selected_below_in_batch(item, batch):
                dependents[below.uid] = below
                depends_on.setdefault(below.uid, []).append(item)
        conflicts = [
            Conflict(searched_for[uid], dependents[uid], depends_on[uid])
            for uid in depends_on
            if uid in searched_for
        ]
        with_search_result = {
            item.uid for conflict in conflicts for item in conflict.depends_on
        }
        without = [
            uid
            for uid, items in depends_on.items()
            if uid not in searched_for
            and any(item.uid not in with_search_result for item in items)
        ]
        below_without = {
            uid: {
                below.uid
                for below in self._selected_below_in_batch(dependents[uid], batch)
            }
            for uid in without
        }
        for uid in without:
            if any(uid in below_without[other] for other in without if other != uid):
                continue
            conflicts.append(
                Conflict(
                    dependents[uid].identifier,
                    dependents[uid],
                    depends_on[uid],
                    search_result=False,
                )
            )
        return sorted(
            conflicts,
            key=lambda conflict: (not conflict.search_result, conflict.identifier),
        )

    def _moves_when_restored(self, item: DatabaseItem) -> bool:
        """Whether a deleted item another batch depends on is moved into
        that batch when restored for it: when it is frozen, or when nothing in
        the project in its own batch depends on it."""
        return item.frozen or not self._selected_below_in_batch(item, item.batch)

    def _selected_below_in_batch(
        self, item: DatabaseItem, batch: DatabaseBatch
    ) -> list[DatabaseItem]:
        """The items of ``batch`` in the project below ``item``, directly or
        through other items, each once.

        Found through what is below it in any batch, so that an item of the
        batch under one of another batch under ``item`` is found too.

        Parameters
        ----------
        item: DatabaseItem
            The item to look below.
        batch: DatabaseBatch
            The batch the items are of.

        Returns
        -------
        list[DatabaseItem]
            The items.
        """
        return [
            below
            for below in self._database_service.walk_item_descendants(item)
            if below.uid != item.uid and below.batch_uid == batch.uid and below.selected
        ]

    def selection_trees(
        self, item_uids: Sequence[UUID], select: bool
    ) -> list[SelectionTree] | None:
        """What putting items into the project, or taking them out, could
        change with them, as two trees per item for a curator to choose from.

        The items are taken together: each node says whether the schema would
        have it change once all of them have, worked out by running the
        cascade for each and rolling it all back. Removing every case of a
        patient offers the patient; removing one of several does not. Choosing
        every default is the same as not choosing at all.
        """
        with self._database_service.get_session(commit=False) as session:
            named = self._named_for_selection(item_uids, session)
            if named is None:
                return None
            defaults: set[UUID] = set()
            for item in named:
                if select:
                    outcome = self._selection_cascade.select(
                        item, session, note_validity=False
                    )
                else:
                    outcome = self._selection_cascade.deselect(
                        item, session, note_validity=False
                    )
                defaults |= {step.item.uid for step in outcome.steps}
            session.rollback()
            named = [
                self._database_service.get_item(session, item_uid)
                for item_uid in item_uids
            ]
            # One named item is never a node in another's tree: it changes
            # because it was asked for, not as a choice.
            named_uids = frozenset(item.uid for item in named)
            downs = {
                item.uid: self._selection_tree_nodes(
                    item, select, defaults, upward=False, path=named_uids
                )
                for item in named
            }
            in_trees = set(named_uids)
            for down in downs.values():
                in_trees |= self._tree_uids(down)
            return [
                SelectionTree(
                    uid=item.uid,
                    identifier=item.identifier,
                    schema_uid=item.schema_uid,
                    select=select,
                    up=self._selection_tree_nodes(
                        item,
                        select,
                        defaults,
                        upward=True,
                        path=named_uids,
                        in_trees=in_trees,
                    ),
                    down=downs[item.uid],
                )
                for item in named
            ]

    def _named_for_selection(
        self, item_uids: Sequence[UUID], session: Session
    ) -> list[DatabaseItem] | None:
        """The items a selection names, or ``None`` if any is missing. Refused
        outright where one is in a locked batch."""
        named: list[DatabaseItem] = []
        for item_uid in item_uids:
            item = self._database_service.get_optional_item(session, item_uid)
            if item is None:
                return None
            if item.locked:
                raise NotAllowedActionError(
                    f"Cannot change whether {item.identifier} is in the project: "
                    f"its batch is locked."
                )
            named.append(item)
        return named

    def _chosen_for_selection(
        self,
        named: Sequence[DatabaseItem],
        chosen_uids: Sequence[UUID],
        session: Session,
    ) -> list[DatabaseItem] | None:
        """The items chosen to change with the named ones, or ``None`` if any
        is missing.

        Refused where one is not in the hierarchy of any named item: what is
        chosen comes from their trees, and a request naming anything else is
        not one the dialog makes. Checked against everything the named items
        are connected to, which takes in all their trees could offer.
        """
        chosen: list[DatabaseItem] = []
        for chosen_uid in chosen_uids:
            item = self._database_service.get_optional_item(session, chosen_uid)
            if item is None:
                return None
            chosen.append(item)
        if not chosen:
            return chosen
        connected = self._connected(named)
        unrelated = [item for item in chosen if item.uid not in connected]
        if unrelated:
            raise NotAllowedActionError(
                f"Cannot change {', '.join(item.identifier for item in unrelated)} "
                f"with {', '.join(item.identifier for item in named)}: not in the "
                f"same hierarchy."
            )
        return chosen

    def _connected(self, named: Sequence[DatabaseItem]) -> set[UUID]:
        """Everything the named items are related to, on and on, in either
        direction."""
        found: set[UUID] = set()
        queue: deque[DatabaseItem] = deque(named)
        while queue:
            item = queue.popleft()
            if item.uid in found:
                continue
            found.add(item.uid)
            queue.extend(self._selection_cascade.neighbours(item))
        return found

    @staticmethod
    def _refuse_locked(
        outcome: CascadeOutcome, select: bool, named: Sequence[DatabaseItem]
    ) -> None:
        """Undo the flips and refuse, if any of them is in a locked batch."""
        locked = [step.item for step in outcome.steps if step.item.locked]
        if not locked:
            return
        for step in outcome.steps:
            step.item.selected = not select
        locked_identifiers = ", ".join(locked_item.identifier for locked_item in locked)
        named_identifiers = ", ".join(item.identifier for item in named)
        raise NotAllowedActionError(
            f"Cannot change whether {named_identifiers} is in the project: "
            f"it would change {locked_identifiers}, whose batch is locked."
        )

    def _selection_tree_nodes(
        self,
        item: DatabaseItem,
        select: bool,
        defaults: set[UUID],
        upward: bool,
        path: frozenset[UUID],
        in_trees: set[UUID] | None = None,
    ) -> list[SelectionTreeNode]:
        """The nodes one step up or down from ``item`` that are not already
        the way the change would leave them, each with what is beyond it in
        the same direction. ``path`` is what the branch has come through, so
        a relation leading back is not followed round."""
        related = (
            self._selection_cascade.holders(item)
            if upward
            else self._selection_cascade.dependents(item)
        )
        nodes: list[SelectionTreeNode] = []
        for other in sorted(related, key=lambda other: other.identifier):
            if other.uid in path or other.selected == select:
                continue
            default = other.uid in defaults
            # Taking out something the item belongs to takes everything else
            # that belongs to it. Offered only where the schema would take it
            # anyway, since then there is nothing else of it left to take.
            selectable = not other.locked and (not upward or select or default)
            with_it = (
                self._goes_with(other, select, defaults, in_trees or set())
                if upward
                else []
            )
            nodes.append(
                SelectionTreeNode(
                    uid=other.uid,
                    identifier=other.identifier,
                    schema_uid=other.schema_uid,
                    item_value_type=other.item_value_type,
                    default=default,
                    selectable=selectable,
                    curator_excluded=other.curator_excluded,
                    locked=other.locked,
                    children=self._selection_tree_nodes(
                        other,
                        select,
                        defaults,
                        upward,
                        path | {other.uid},
                        in_trees,
                    ),
                    with_it=with_it,
                )
            )
        return self._without_shortcuts(nodes)

    @classmethod
    def _without_shortcuts(
        cls, nodes: list[SelectionTreeNode]
    ) -> list[SelectionTreeNode]:
        """Siblings, less any that is also further along under another of
        them: a specimen related to its being directly and through its case
        is shown under the case only. The direct relation adds nothing to the
        choice, since the node is one item wherever it is drawn."""
        further_along = [cls._tree_uids(node.children) for node in nodes]
        return [
            node
            for position, node in enumerate(nodes)
            if not any(
                node.uid in descendants
                for other_position, descendants in enumerate(further_along)
                if other_position != position
            )
        ]

    def _goes_with(
        self,
        item: DatabaseItem,
        select: bool,
        defaults: set[UUID],
        in_trees: set[UUID],
    ) -> list[SelectionTreeNode]:
        """What else below ``item`` the cascade changes with it, and is not
        already in either tree: found by walking down from it through what
        the cascade changed."""
        found: dict[UUID, DatabaseItem] = {}
        queue: deque[DatabaseItem] = deque(self._selection_cascade.dependents(item))
        while queue:
            other = queue.popleft()
            if (
                other.uid in found
                or other.uid in in_trees
                or other.uid not in defaults
                or other.selected == select
            ):
                continue
            found[other.uid] = other
            queue.extend(self._selection_cascade.dependents(other))
        return [
            SelectionTreeNode(
                uid=other.uid,
                identifier=other.identifier,
                schema_uid=other.schema_uid,
                item_value_type=other.item_value_type,
                default=True,
                selectable=not other.locked,
                curator_excluded=other.curator_excluded,
                locked=other.locked,
            )
            for other in sorted(found.values(), key=lambda other: other.identifier)
        ]

    @classmethod
    def _tree_uids(cls, nodes: Iterable[SelectionTreeNode]) -> set[UUID]:
        uids: set[UUID] = set()
        for node in nodes:
            uids.add(node.uid)
            uids |= cls._tree_uids(node.children)
        return uids

    def update(self, item: AnyItem) -> AnyItem | None:
        with self._database_service.get_session() as session:
            existing_item = self._database_service.get_optional_item(session, item.uid)
            if existing_item is None:
                return None
            # Before anything is read or written: a locked item is not edited,
            # and the work of working out what the edit would mean is work for
            # an edit that is not going to happen.
            self._schema_service.assert_can_change(existing_item, session)
            self._raise_if_locked_edit(existing_item, item)
            # Read before the edit, and read as validity is expected to stand
            # at this point in the batch's life: only a save that crosses
            # between valid and not has anything to say. One that leaves an
            # already-invalid item invalid is somebody working on it, and one
            # that leaves out what the import has not delivered yet is not the
            # curator's doing.
            was_valid = self._validation_service.item_is_valid_for_now(
                existing_item, session
            )
            # Also before: the edit may be the removal of the last link upward,
            # and after it there is no way left to tell what this was part of.
            review_unit = self._review_service.review_unit_of(existing_item)
            orphan_holder = self._orphan_holder_of(existing_item)
            existing_item.name = item.name
            existing_item.identifier = item.identifier
            existing_item.comment = item.comment
            if isinstance(existing_item, DatabaseSample):
                if not isinstance(item, Sample):
                    raise TypeError(f"Expected Sample, got {type(item)}.")
                existing_item.parents = set(
                    self._database_service.get_sample(session, parent)
                    for schema_parents in item.parents.values()
                    for parent in schema_parents
                )
                existing_item.children = set(
                    self._database_service.get_sample(session, child)
                    for schema_children in item.children.values()
                    for child in schema_children
                )
                existing_item.images = set(
                    self._database_service.get_image(session, image)
                    for schema_images in item.images.values()
                    for image in schema_images
                )
                existing_item.observations = set(
                    self._database_service.get_observation(session, observation)
                    for schema_observations in item.observations.values()
                    for observation in schema_observations
                )
            elif isinstance(existing_item, DatabaseImage):
                if not isinstance(item, Image):
                    raise TypeError(f"Expected Image, got {type(item)}.")
                existing_item.samples = set(
                    self._database_service.get_sample(session, sample)
                    for schema_samples in item.samples.values()
                    for sample in schema_samples
                )
            elif isinstance(existing_item, DatabaseAnnotation):
                if not isinstance(item, Annotation):
                    raise TypeError(f"Expected Annotation, got {type(item)}.")
                existing_item.image = (
                    self._database_service.get_image(session, item.image[1])
                    if item.image is not None
                    else None
                )
            elif isinstance(existing_item, DatabaseObservation):
                if not isinstance(item, Observation):
                    raise TypeError(f"Expected Observation, got {type(item)}.")
                if item.sample is not None:
                    existing_item.sample = self._database_service.get_sample(
                        session, item.sample[1]
                    )
                elif item.image is not None:
                    existing_item.image = self._database_service.get_image(
                        session, item.image[1]
                    )
                elif item.annotation is not None:
                    existing_item.annotation = self._database_service.get_annotation(
                        session, item.annotation[1]
                    )
            else:
                raise TypeError(f"Unknown item type {existing_item}.")
            mappers = [
                mapper
                for group in existing_item.batch.project.mapper_groups
                for mapper in self._database_service.get_mapper_group(
                    session, group
                ).mappers
            ]
            attributes = self._mapper_service.apply_mappers_to_attributes(
                item.attributes.values(),
                mappers,
                validate=False,
                session=session,
            )
            self._attribute_service.update_for_item(
                existing_item, attributes, session=session
            )
            self._tag_service.update_for_item(existing_item, item.tags, session=session)
            # Stamped here rather than taken from the item: this is the one
            # path a user's save comes through, and a client that sent its own
            # time would report its clock instead of when the save happened.
            existing_item.last_saved = datetime.now()
            # Parked before validating, so that what is validated is where the
            # image ended up.
            self._park_on_orphan_holder(existing_item, orphan_holder)
            self._validation_service.validate_item_relations(existing_item, session)
            self._review_service.item_validity_changed(
                existing_item.uid,
                was_valid,
                self._validation_service.item_is_valid_for_now(existing_item, session),
                review_unit=review_unit,
                session=session,
            )
            return existing_item.model

    def get_hierarchy(
        self, item_uid: UUID, hierarchy_layout_uid: UUID
    ) -> HierarchyNode | None:
        """What hangs under an item, nested as it hangs, None for an item that
        is not there.

        The layout, of the root of the item's project, decides how far the tree
        reaches and what each row says: an item of a schema the layout does not
        name is not shown, and nothing under it is either.

        Raises
        ------
        NotFoundError
            If the root has no hierarchy layout of the uid.
        """
        with self._database_service.get_session() as session:
            item = self._database_service.get_optional_item(session, item_uid)
            if item is None:
                return None
            layout = self._schema_service.root_of(item, session).get_hierarchy_layout(
                hierarchy_layout_uid
            )
            if layout is None:
                raise NotFoundError(
                    f"Hierarchy layout {hierarchy_layout_uid} not found"
                )
            levels = {level.schema_uid: level for level in layout.levels}
            return self._build_hierarchy_node(
                item,
                orphan=False,
                ancestors=frozenset(),
                levels=levels,
                session=session,
            )

    def _build_hierarchy_node(
        self,
        item: DatabaseItem,
        orphan: bool,
        ancestors: frozenset[UUID],
        levels: Mapping[UUID, HierarchyLevelLayout],
        session: Session,
    ) -> HierarchyNode:
        schema = self._schema_service.root_of(item, session).items[item.schema_uid]
        level = levels.get(item.schema_uid)
        children = sorted(
            (
                child
                for child in self._database_service.get_children(item)
                if child.uid not in ancestors and child.schema_uid in levels
            ),
            key=self._label_sort_key,
        )
        return HierarchyNode(
            uid=item.uid,
            identifier=item.identifier,
            name=item.name,
            pseudonym=item.pseudonym,
            schema_uid=item.schema_uid,
            schema_display_name=schema.display_name,
            item_value_type=item.item_value_type,
            valid=item.valid,
            # Both, rather than one flag saying three things: what the item is
            # short of is one question, and whether that is anyone's to see to
            # yet is another. The row draws them together; nothing else has to.
            pending=self._validation_service.item_is_pending(item, session),
            orphan=orphan,
            selected=item.selected,
            locked=item.locked,
            # In the order the layout names them, not the item's: an item holds
            # its attributes in a set, and a row that lists them in a different
            # order from the row above it cannot be read down the column.
            attributes=self._layout_attributes(item, level),
            children=[
                self._build_hierarchy_node(
                    child,
                    self._is_orphan_link(item, child),
                    ancestors | {item.uid},
                    levels,
                    session,
                )
                for child in children
            ],
        )

    @staticmethod
    def _layout_attributes(
        item: DatabaseItem, level: HierarchyLevelLayout | None
    ) -> dict[str, AnyAttribute]:
        """The attributes the level asks for, in the order it asks for them.

        In the layout's order rather than the item's: an item holds its
        attributes in a set, and a row that lists them in a different order
        from the row above it cannot be read down the column.

        A private attribute answers to its tag here as well: a level shows
        what it names and nothing else, so naming one is asking for it. What
        an item was filed under in the system it came from is private -- it
        says where the item came from rather than what it is -- and it is
        what a curator moving a row reads to work out where the row belongs.
        """
        if level is None:
            return {}
        by_tag = {
            attribute.tag: attribute
            for attribute in chain(item.attributes, item.private_attributes)
        }
        return {
            attribute.tag: by_tag[attribute.tag].model
            for attribute in level.attributes
            if attribute.tag in by_tag
        }

    @staticmethod
    def _label_sort_key(item: DatabaseItem) -> list[tuple[int, int, str]]:
        """Order items by what they are called, counting numbers as numbers.

        By the name where there is one, since that is what a tree shows, and
        digit runs compared as values: sorted as text, slide 10 comes between
        1 and 3, which is not an order anyone reads a list in.

        Examples
        --------
        >>> sorted(["10", "3", "1"], key=lambda name: ItemService._label_sort_key(
        ...     type("Item", (), {"name": name, "identifier": name})()
        ... ))
        ['1', '3', '10']
        """
        label = item.name or item.identifier
        return [
            (0, int(part), "") if part.isdigit() else (1, 0, part.lower())
            for part in re.split(r"(\d+)", label)
            if part != ""
        ]

    def _is_orphan_link(self, parent: DatabaseItem, child: DatabaseItem) -> bool:
        """Whether the child hangs under the parent by an orphan relation."""
        if not isinstance(parent, DatabaseSample) or not isinstance(
            child, DatabaseImage
        ):
            return False
        schema = self._schema_service.root_of(child).items[child.schema_uid]
        if not isinstance(schema, ImageSchema):
            return False
        return any(
            relation.orphan and relation.sample_uid == parent.schema_uid
            for relation in schema.samples
        )

    def _raise_if_locked_edit(self, existing: DatabaseItem, item: AnyItem) -> None:
        """Refuse an edit to a locked item, for the parts a lock covers.

        A locked batch has been curated and its images are on their way out, so
        what the bundle carries is fixed: the identifier, the name, the
        attributes and where the item sits in the hierarchy. What is only ours
        stays editable — the comment and the tags are not exported, the review
        status says something about the curation rather than about the item, and
        a later batch may still hang something off this one.
        """
        if not existing.locked:
            return
        if item.identifier != existing.identifier or item.name != existing.name:
            raise NotAllowedActionError(
                f"Cannot rename {existing.identifier}: its batch is locked."
            )
        if self._parents_of(item) != self._parents_of(existing.model):
            raise NotAllowedActionError(
                f"Cannot move {existing.identifier}: its batch is locked."
            )

    @staticmethod
    def _parents_of(item: AnyItem) -> set[UUID]:
        """What the item hangs from, whatever kind of item it is."""
        if isinstance(item, Sample):
            return {parent for parents in item.parents.values() for parent in parents}
        if isinstance(item, Image):
            return {sample for samples in item.samples.values() for sample in samples}
        if isinstance(item, Annotation):
            return {item.image[1]} if item.image is not None else set()
        if isinstance(item, Observation):
            return {
                reference[1]
                for reference in (item.sample, item.image, item.annotation)
                if reference is not None
            }
        return set()

    def _orphan_holder_of(self, item: DatabaseItem) -> DatabaseSample | None:
        """Where this image would be parked if it lost the sample it is of.

        The orphan relation names the schema that holds what has nowhere else
        to go; this is the item of that schema the image hangs under now. Read
        before an edit, since the edit may be what cuts the way up to it.
        """
        if not isinstance(item, DatabaseImage):
            return None
        schema = self._schema_service.root_of(item).items[item.schema_uid]
        if not isinstance(schema, ImageSchema):
            return None
        holder_schema_uids = {
            relation.sample_uid for relation in schema.samples if relation.orphan
        }
        if not holder_schema_uids:
            return None
        holder = self._database_service.get_ancestor(item, holder_schema_uids)
        return holder if isinstance(holder, DatabaseSample) else None

    def _park_on_orphan_holder(
        self, item: DatabaseItem, holder: DatabaseSample | None
    ) -> bool:
        """Hang an image that has lost the sample it is of on the orphan
        holder, and say whether it was moved.

        An image with nothing above it is not merely invalid, it is out of
        reach: it appears under nothing, so whoever is sent to look at what it
        was part of has no way to get to it. Parked, it stays invalid, and
        stops being so when somebody puts it on the sample it is really of.

        A link through an orphan relation does not count as somewhere to be, so
        an image already parked, whose sample is then taken away, stays where
        it is.
        """
        if holder is None or not isinstance(item, DatabaseImage):
            return False
        schema = self._schema_service.root_of(item).items[item.schema_uid]
        if not isinstance(schema, ImageSchema):
            return False
        holder_schema_uids = {
            relation.sample_uid for relation in schema.samples if relation.orphan
        }
        if any(sample.schema_uid not in holder_schema_uids for sample in item.samples):
            return False
        if holder in item.samples:
            return False
        item.samples = {holder}
        return True

    def add(
        self,
        item: AnyItem,
        mappers: Sequence[DatabaseMapper | Mapper | UUID] | None = None,
        session: Session | None = None,
        validate_relations: bool = True,
        flush: bool = True,
        unit: AddUnit | None = None,
    ) -> AnyItem:
        """Store an item, mapping and validating it.

        Parameters
        ----------
        validate_relations: bool
            Whether to validate the item's relations here. Turned off by a
            caller adding a group of related items, which validates them
            together once they are all stored — see
            :py:meth:`ValidationService.validate_relations_for`. Off, the item
            is left with whatever ``valid_relations`` it had, so a caller that
            turns it off owes the item that pass.
        flush: bool
            Whether to flush the item to the database before returning. Turned
            off by a caller adding a group of items to a session that
            autoflushes, which writes them out as soon as anything needs to
            read them and flushes once when the group is done.
        unit: AddUnit | None
            The group this item is being added as part of, holding the lookups
            its items share and what they have created so far. Given one, this
            call queries for none of it -- see :py:class:`AddUnit`.
        """
        with self._database_service.get_session(session) as session:
            if unit is None:
                # A unit is checked once, for the whole of its result.
                self._schema_service.assert_can_change(
                    self._database_service.get_dataset(session, item.dataset_uid),
                    session,
                )
            if mappers is None:
                mappers = self._mappers_for_item(item, session)
            item_key = (item.dataset_uid, item.schema_uid, item.identifier)
            if unit is None:
                existing_item = self._database_service.get_optional_item_by_identifier(
                    session, item.identifier, item.schema_uid, item.dataset_uid
                )
            else:
                existing_item = unit.existing_items.get(item_key)
            if existing_item is not None:
                if isinstance(existing_item, DatabaseSample) and isinstance(
                    item, Sample
                ):
                    # Through the unit's own map, for the reason
                    # :py:meth:`DatabaseService.get_related_sample` gives: the
                    # items an import relates to it are the ones it stored a
                    # moment ago and has not flushed, which the session cannot
                    # answer for without writing them out.
                    known = unit.created if unit is not None else None
                    existing_item.children.update(
                        self._database_service.get_related_sample(session, child, known)
                        for schema_children in item.children.values()
                        for child in schema_children
                    )
                    existing_item.parents.update(
                        self._database_service.get_related_sample(
                            session, parent, known
                        )
                        for schema_parents in item.parents.values()
                        for parent in schema_parents
                    )
                    if validate_relations:
                        self._validation_service.validate_item_relations(
                            existing_item, session
                        )
                self._logger.info(
                    f"Item {item.uid, item.identifier, item.schema_uid} "
                    f"already exists as {existing_item.uid}."
                )
                return existing_item.model

            self._reject_pseudonym_in_use(item, unit, session)
            attributes = self._mapper_service.apply_mappers_to_attributes(
                item.attributes.values(),
                mappers,
                validate=False,
                session=session,
                cache=unit.mapper_cache if unit is not None else None,
            )
            database_attributes = self._attribute_service.create_or_update_attributes(
                attributes,
                session=session,
                existing=unit.existing_attributes if unit is not None else None,
            )
            private_attributes = (
                self._attribute_service.create_or_update_private_attributes(
                    item.private_attributes.values(),
                    session=session,
                    existing=(
                        unit.existing_private_attributes if unit is not None else None
                    ),
                )
            )

            database_item = self._database_service.add_item(
                session,
                item,
                attributes=database_attributes,
                private_attributes=private_attributes,
                known=unit.created if unit is not None else None,
            )
            database_item.review_status = item.review_status
            if unit is not None:
                unit.existing_items[item_key] = database_item
                unit.created[database_item.uid] = database_item
                if database_item.pseudonym is not None:
                    unit.existing_pseudonyms[
                        (
                            database_item.dataset_uid,
                            database_item.schema_uid,
                            database_item.pseudonym,
                        )
                    ] = database_item
            self._validation_service.validate_item_attributes(database_item, session)
            self._validation_service.validate_item_pseudonym(database_item, session)
            if validate_relations:
                self._validation_service.validate_item_relations(database_item, session)
            if flush:
                session.flush()
            return database_item.model

    def add_search_result(
        self,
        result: MetadataSearchResult,
        mappers: Sequence[DatabaseMapper | Mapper | UUID] | None = None,
        session: Session | None = None,
    ) -> UUID | None:
        """Add every item from a successful ``MetadataSearchResult`` in
        dependency order and return the entry-level item's DB UID for the
        caller to record with ``mark_complete``.

        Every review unit the result produced is flagged if anything under it
        came out short of what the import was supposed to supply. Here rather
        than in the caller: the items have just been stored and validated, so
        this is where the answer first exists, and the units are the ones this
        call built.

        Importers that generate fresh UUIDs per run (e.g. ``uuid4`` rather
        than a deterministic hash) hit a failure mode on re-import: when
        an item is deduped by ``(identifier, schema_uid, dataset_uid)`` to
        an existing DB row, that row's UID is returned but the *fresh* UID
        is never inserted. Subsequent items whose parent fields reference
        the fresh UID then fail their strict ``get_sample``/``get_image``/
        ... lookup with ``ValueError: Sample with uid X does not exist``.

        This method maintains a fresh→DB UID remap across the sequence and
        rewrites every item's forward references (Sample.parents,
        Image.samples, Annotation.image, Observation.{sample,image,
        annotation}) before calling :py:meth:`add`. The returned UID is
        ``result.item_uid`` translated through the same remap, so callers
        record the correct entry-level row after dedup.

        Result items must be supplied in dependency order — same contract
        as :py:class:`MetadataSearchResult`.

        An item this result creates may be one another import is creating at
        the same moment: two cases of one patient produce that patient twice,
        and the two may be imported concurrently. The dedup lookup cannot see
        an insert the other transaction has not committed yet, so both find
        nothing and both insert, and the unique constraint on
        ``(dataset_uid, schema_uid, identifier)`` fails the loser. Answered by
        redoing the result once: the row the winner committed is then there to
        be found, and the second import uses it rather than making its own.
        Both attempts are made inside a savepoint, so a result is still stored
        whole or not at all.
        """
        with self._database_service.get_session(session) as session:
            try:
                with session.begin_nested():
                    return self._add_search_result(result, mappers, session)
            except IntegrityError:
                self._logger.info(
                    f"Search result {result.identifier} met an item another "
                    f"import created first. Redoing it so that item is used."
                )
            with session.begin_nested():
                return self._add_search_result(result, mappers, session)

    def _add_search_result(
        self,
        result: MetadataSearchResult,
        mappers: Sequence[DatabaseMapper | Mapper | UUID] | None,
        session: Session,
    ) -> UUID | None:
        """One attempt at :py:meth:`add_search_result`, see there."""
        uid_remap: dict[UUID, UUID] = {}
        added_uids: list[UUID] = []
        if not result.items:
            # Nothing to store, and no dataset to ask what can be stored.
            return result.item_uid
        # Read before the unit starts adding: the items of a result share a
        # dataset, and with it the root of the project it belongs to.
        dataset_uid = result.items[0].dataset_uid
        self._schema_service.assert_can_change(
            self._database_service.get_dataset(session, dataset_uid), session
        )
        root = self._schema_service.root_of_dataset(dataset_uid, session)
        # Everything the items of this result share, looked up once for all of
        # them. Nothing in the loop below queries, so nothing in it flushes,
        # and the whole result goes out in the one flush after it.
        unit = AddUnit(
            existing_items=self._database_service.get_items_by_identifier(
                session, result.items
            ),
            existing_attributes=self._database_service.get_optional_attributes(
                session,
                [
                    attribute
                    for item in result.items
                    for attribute in item.attributes.values()
                ],
            ),
            existing_private_attributes=self._database_service.get_optional_attributes(
                session,
                [
                    attribute
                    for item in result.items
                    for attribute in item.private_attributes.values()
                ],
            ),
            existing_pseudonyms=self._database_service.get_items_by_pseudonym(
                session, result.items
            ),
        )
        if mappers is not None:
            # What mapping the result needs, read before any of it is stored.
            # Left to the attributes, the first of each schema reads it from
            # the middle of the loop -- and a read there writes out everything
            # waiting, which is what the unit exists to avoid.
            self._mapper_service.prime_cache(
                session,
                unit.mapper_cache,
                {
                    attribute.schema_uid
                    for item in result.items
                    for attribute in item.attributes.values()
                },
                mappers,
            )
        for item in result.items:
            self._remap_item_relation_refs(item, uid_remap)
            db_item = self.add(
                item,
                mappers,
                session=session,
                validate_relations=False,
                flush=False,
                unit=unit,
            )
            added_uids.append(db_item.uid)
            if db_item.uid != item.uid:
                uid_remap[item.uid] = db_item.uid
        session.flush()
        # Once, here, rather than per item above: the items arrive in
        # dependency order, so validating each as it lands revalidates
        # every relation already stored against it, and the answer is only
        # settled once the last of them is in.
        self._validation_service.validate_relations_for(added_uids, session)
        self._review_service.raise_imported_issues(result, uid_remap, session)
        for unit_uid in self._review_service.review_unit_uids_in(
            result, uid_remap, root
        ):
            self._review_service.check_imported_review_unit(unit_uid, session)
        if result.item_uid is None:
            return None
        return uid_remap.get(result.item_uid, result.item_uid)

    def get_neighbours(
        self,
        item_uid: UUID,
        batch_uid: UUID | None = None,
        pseudonym_mode: bool = False,
    ) -> ItemNeighbours:
        """What comes before and after an item among those of its own kind.

        By identifier, or by pseudonym where that is what is shown: a view of
        one item is stepped through in the order the items are named in, which
        is the order every list of them is read in.

        Within one batch when a batch is given, since the lists an item is
        opened from there are a batch's and stepping must not walk out of the
        batch being worked. Across the whole dataset when it is not, for the
        views that are the dataset's rather than a batch's.

        Only the names and the uids are read. Building each sibling in full to
        answer with two uids costs the whole batch's attributes on every item
        opened.
        """

        def name(identifier: str, pseudonym: str | None, uid: UUID) -> str:
            if not pseudonym_mode:
                return identifier
            return pseudonym or f"ANON-{str(uid)[:8].upper()}"

        with self._database_service.get_session() as session:
            item = self._database_service.get_item(session, item_uid)
            siblings = sorted(
                (name(identifier, pseudonym, uid), uid)
                for uid, identifier, pseudonym in self._database_service.get_item_names(
                    session,
                    item.schema_uid,
                    item.dataset_uid,
                    batch_uid,
                )
            )
            uids = [uid for _, uid in siblings]
            index = uids.index(item_uid) if item_uid in uids else -1
            return ItemNeighbours(
                previous_uid=uids[index - 1] if index > 0 else None,
                next_uid=uids[index + 1] if -1 < index < len(uids) - 1 else None,
            )

    @staticmethod
    def _remap_item_relation_refs(
        item: AnyItem, uid_remap: Mapping[UUID, UUID]
    ) -> None:
        """Rewrite ``item``'s references to other items using ``uid_remap``.

        Covers every relation that ``add_item`` resolves via strict
        ``get_sample``/``get_image``/``get_annotation``/``get_observation``:
        Sample.parents, Sample.children, Image.samples, Annotation.image, and
        Observation.{sample,image,annotation}. Refs not in the remap are
        left untouched.
        """
        if isinstance(item, Sample):
            for schema_uid in list(item.parents.keys()):
                item.parents[schema_uid] = [
                    uid_remap.get(uid, uid) for uid in item.parents[schema_uid]
                ]
            # Children as well as parents: the items arrive lowest first, so a
            # being's children are items already stored, and one of them that
            # deduped to a row of its own leaves the being holding a uid
            # nothing inserted.
            for schema_uid in list(item.children.keys()):
                item.children[schema_uid] = [
                    uid_remap.get(uid, uid) for uid in item.children[schema_uid]
                ]
        elif isinstance(item, Image):
            for schema_uid in list(item.samples.keys()):
                item.samples[schema_uid] = [
                    uid_remap.get(uid, uid) for uid in item.samples[schema_uid]
                ]
        elif isinstance(item, Annotation):
            if item.image is not None:
                schema_uid, parent_uid = item.image
                item.image = (schema_uid, uid_remap.get(parent_uid, parent_uid))
        elif isinstance(item, Observation):
            if item.sample is not None:
                schema_uid, parent_uid = item.sample
                item.sample = (schema_uid, uid_remap.get(parent_uid, parent_uid))
            if item.image is not None:
                schema_uid, parent_uid = item.image
                item.image = (schema_uid, uid_remap.get(parent_uid, parent_uid))
            if item.annotation is not None:
                schema_uid, parent_uid = item.annotation
                item.annotation = (
                    schema_uid,
                    uid_remap.get(parent_uid, parent_uid),
                )

    def create(
        self,
        item_schema: UUID | ItemSchema,
        batch: UUID | Batch | DatabaseBatch,
        target_parent_uids: Sequence[UUID] | None = None,
        identifier: str | None = None,
        session: Session | None = None,
        name: str | None = None,
        mappable_values: Mapping[str, str] | None = None,
    ) -> AnyItem | None:
        """Create a new item and persist it in one atomic ``add()`` call.

        Parameters
        ----------
        name: str | None
            Name to give the item. Falls back to the configured
            ``ItemNamingFactoryInterface`` when not provided.
        mappable_values: Mapping[str, str] | None
            Values for mapping to resolve, by the tag of the top-level
            attribute each is given to, as an import would leave them.
        """
        parent_uids = list(target_parent_uids or ())
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if batch.status == BatchStatus.LOCKED:
                raise NotAllowedActionError(
                    f"Cannot add to batch {batch.uid}: it is locked."
                )
            self._schema_service.assert_can_change(batch.project, session)
            root = self._schema_service.root_of(batch.project, session)
            if isinstance(item_schema, UUID):
                item_schema = root.items[item_schema]
            mappers = [
                mapper
                for group in batch.project.mapper_groups
                for mapper in group.mappers
            ]
            parents = self._validate_target_parents(
                root, item_schema, parent_uids, session
            )
            new_item = self._build_new_item_model(
                item_schema, batch.project.dataset_uid, batch.uid, parents
            )
            for tag, value in (mappable_values or {}).items():
                attribute = new_item.attributes.get(tag)
                if attribute is None:
                    raise ValueError(
                        f"Schema '{item_schema.name}' has no attribute '{tag}'."
                    )
                new_item.attributes[tag] = attribute.model_copy(
                    update={"mappable_value": value}
                )
            # The project can be changed, as asserted above.
            new_item.identifier = self._resolve_identifier(
                True, root, new_item, identifier
            )
            new_item.name = (
                name if name is not None else self._resolve_name(True, new_item)
            )
            new_item.pseudonym = self._resolve_pseudonym(True, new_item)
            return self.add(new_item, mappers, session=session)

    def suggest_child(
        self,
        item_schema: UUID | ItemSchema,
        parent_uid: UUID,
    ) -> NewChildSuggestion:
        """What adding an item of this schema under ``parent_uid`` would do.

        The naming the create would apply, offered before it happens so that
        whoever adds an item is shown the name rather than asked to invent one,
        together with the item already carrying that name where there is one:
        ``add`` hands that one back rather than making another, which amounts
        to a restore where it has been removed from the project. Nothing is
        written; the item is built and thrown away.
        """
        with self._database_service.get_session() as session:
            parent = self._database_service.get_item(session, parent_uid)
            # What the client is offered: named as the create would name it.
            can_change = self._schema_service.can_change(parent, session)
            root = self._schema_service.root_of(parent, session)
            if isinstance(item_schema, UUID):
                item_schema = root.items[item_schema]
            new_item = self._build_new_item_model(
                item_schema,
                parent.dataset_uid,
                parent.batch_uid,
                [parent.model],
            )
            identifier = self._resolve_identifier(can_change, root, new_item, None)
            existing = self._database_service.get_optional_item_by_identifier(
                session, identifier, item_schema.uid, parent.dataset_uid
            )
            if existing is None:
                return NewChildSuggestion(identifier=identifier)
            return NewChildSuggestion(
                identifier=identifier,
                existing_uid=existing.uid,
                existing_in_project=existing.selected,
            )

    def get_for_schema(
        self,
        item_schema_uid: UUID,
        dataset_uid: UUID,
        batch_uid: UUID | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attribute_filters: Sequence[AttributeFilter] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[AnyItem]:
        with self._database_service.get_session() as session:
            items = self._get_for_schema(
                session,
                item_schema_uid,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                relation_filters,
                tag_filter,
                sorting,
                selected,
                validity,
                review_status,
                status_filter,
                load_relations=True,
                uids=uids,
            )

            # Said on the row rather than worked out again in the table: the
            # rule that draws it is the one the filter and the sort just asked
            # the database, and two of them would drift.
            rows = []
            for item in items:
                row = item.model
                row.pending = self._validation_service.item_is_pending(item, session)
                rows.append(row)
            return rows

    def get_identities_for_schema(
        self,
        item_schema_uid: UUID,
        dataset_uid: UUID,
        batch_uid: UUID | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attribute_filters: Sequence[AttributeFilter] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
    ) -> Iterable[ItemIdentity]:
        with self._database_service.get_session() as session:
            items = self._get_for_schema(
                session,
                item_schema_uid,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                relation_filters,
                tag_filter,
                sorting,
                selected,
                validity,
                review_status,
                status_filter,
            )

            return [item.identity for item in items]

    def get_count_for_schema(
        self,
        item_schema_uid: UUID,
        dataset_uid: UUID,
        batch_uid: UUID | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attribute_filters: Sequence[AttributeFilter] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        uids: Collection[UUID] | None = None,
    ) -> int:
        with self._database_service.get_session() as session:
            root = self._schema_service.root_of_dataset(dataset_uid, session)
            item_schema = root.items.get(item_schema_uid)
            if item_schema is None:
                raise NotFoundError(f"Item schema {item_schema_uid} not found")
            return self._database_service.get_item_count(
                session,
                item_schema,
                dataset_uid,
                batch_uid,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                relation_filters=relation_filters,
                tag_filter=tag_filter,
                selected=selected,
                validity=validity,
                pending_expression=self._validation_service.pending_expression(
                    root, item_schema
                ),
                status_filter=status_filter,
                uids=uids,
            )

    def select_item(
        self,
        item: UUID | Item | DatabaseItem,
        value: bool,
        session: Session | None = None,
    ) -> None:
        """Select or deselect ``item`` with what the schema says must follow
        it, see :py:class:`SelectionCascade`.

        Every item whose ``selected`` flag flips is re-validated so
        ``valid_relations`` reflects the new graph.
        """
        with self._database_service.get_session(session) as session:
            self._schema_service.assert_can_change(
                self._database_service.get_item(session, item), session
            )
            outcome = self._select_item(item, value, session)
            touched = {step.item.uid: step.item for step in outcome.steps}
            self._validate_touched(touched.values(), session, outcome.valid_before)

    def copy(
        self,
        item: UUID | Item | DatabaseItem,
        target_parent_uids: Sequence[UUID] | None = None,
        identifier: str | None = None,
    ) -> AnyItem:
        parent_uids = list(target_parent_uids or ())
        with self._database_service.get_session() as session:
            source = self._database_service.get_item(session, item)
            self._schema_service.assert_can_change(source, session)
            root = self._schema_service.root_of(source, session)
            source_schema = root.items[source.schema_uid]
            parents = self._validate_target_parents(
                root, source_schema, parent_uids, session
            )
            copy = source.model
            copy.uid = uuid.uuid4()
            self._replace_parent_relations(copy, parents)
            # The project can be changed, as asserted above.
            copy.identifier = self._resolve_identifier(True, root, copy, identifier)
            copy.name = self._resolve_name(True, copy)
            copy.pseudonym = self._resolve_pseudonym(True, copy)
            self._reject_pseudonym_in_use(copy, None, session)
            for attribute in copy.attributes.values():
                attribute.uid = uuid.uuid4()
            attributes = self._attribute_service.create_or_update_attributes(
                copy.attributes.values(), session=session
            )
            for private_attribute in copy.private_attributes.values():
                private_attribute.uid = uuid.uuid4()
            private_attributes = (
                self._attribute_service.create_or_update_private_attributes(
                    copy.private_attributes.values(), session=session
                )
            )
            database_copy = self._database_service.add_item(
                session, copy, attributes, private_attributes
            )
            self._validation_service.validate_item_pseudonym(database_copy, session)
            return database_copy.model

    def clear_pseudonyms(
        self, dataset_uid: UUID, session: Session | None = None
    ) -> int:
        """Take the pseudonym off every item of the dataset that has one.

        For a dataset that is to stop carrying the link to what was handed
        over. The pseudonym is what ties an item to the element that went out
        under it, and it is the only thing that does: the identifier the item
        is known by here is private and never written into a bundle.

        Re-minting severs the link too, by leaving nothing that was handed over
        on the item. This says so instead of saying something else: an item
        with no pseudonym is one that stands for nothing that has gone out.

        There is no way back. Nothing mints a pseudonym for an item that
        already exists, so a dataset this has been done to cannot be exported
        again -- which the export refuses on rather than writing a bundle of
        elements nothing can name or point at.

        The items are left saying what they are: one whose schema requires a
        pseudonym is not valid without one, and is marked as such. Nothing is
        flagged for review, which is raised where a dataset is walked rather
        than here.

        Returns how many pseudonyms were taken off.
        """
        with self._database_service.get_session(session) as session:
            self._schema_service.assert_can_change(
                self._database_service.get_dataset(session, dataset_uid), session
            )
            cleared = 0
            for item in self._database_service.get_items_in_dataset(
                session, dataset_uid
            ):
                if item.pseudonym is None:
                    continue
                item.pseudonym = None
                self._validation_service.validate_item_pseudonym(item, session)
                cleared += 1
            return cleared

    def items_missing_pseudonym(
        self,
        dataset_uid: UUID,
        session: Session | None = None,
        batch_uid: UUID | None = None,
    ) -> int:
        """How many items the dataset, or one batch of it exported on its own,
        would go out with that cannot be named.

        An item is referred to in a bundle by its pseudonym and by nothing
        else, and one written without a pseudonym goes in as an element that
        nothing names and nothing can point at -- silently, since what writes
        the bundle leaves out what it has not been given. Counted before an
        export rather than found in one afterwards.

        Only what would be written: an item taken out of the project is not
        exported, and a schema that asks for no pseudonym is not missing one.
        """
        with self._database_service.get_session(session) as session:
            schema_uids = [
                schema.uid
                for schema in self._schema_service.root_of_dataset(
                    dataset_uid, session
                ).items.values()
                if schema.pseudonym_required
            ]
            if not schema_uids:
                return 0
            return self._database_service.count_items_without_pseudonym(
                session, dataset_uid, schema_uids, batch_uid
            )

    def repseudonymize(self, dataset_uid: UUID, session: Session | None = None) -> int:
        """Give every item of the dataset that has a pseudonym a new one.

        A pseudonym is minted once, when the item is created, and read from the
        item by everything that writes the dataset out: the references in the
        exported metadata, the identifiers written into the image files, and
        the lookup that maps them back to real identifiers. Nothing on the way
        out mints one, so a dataset goes out under the same pseudonyms every
        time it is exported. This is what gives it a new set, for a dataset
        that has to go out again unlinkable to what went out before.

        An item without a pseudonym is left without one. Where the schema
        requires one it is already invalid and flagged for review as such, and
        minting one here would settle that without anything having been
        decided.

        Nothing outside the database is touched. Metadata already in the outbox
        carries the old pseudonyms until the project is exported again, and
        images already written carry them inside their files until they are
        written again.

        Returns how many items were given a new pseudonym.
        """
        pseudonym_factory = self._pseudonym_factory
        if pseudonym_factory is None:
            raise ValueError("This application mints no pseudonyms.")
        with self._database_service.get_session(session) as session:
            self._schema_service.assert_can_change(
                self._database_service.get_dataset(session, dataset_uid), session
            )
            root = self._schema_service.root_of_dataset(dataset_uid, session)
            items = list(
                self._database_service.get_items_in_dataset(session, dataset_uid)
            )
            # What is in use has to be known before the first new one is minted,
            # so that a new pseudonym cannot be one an item further down the
            # walk is still using.
            taken = {item.pseudonym for item in items if item.pseudonym is not None}
            probes: dict[UUID, AnyItem] = {}
            changed = 0
            for item in items:
                if item.pseudonym is None:
                    continue
                probe = probes.get(item.schema_uid)
                if probe is None:
                    probe = self._build_new_item_model(
                        root.items[item.schema_uid],
                        dataset_uid,
                        item.batch_uid,
                        [],
                    )
                    probes[item.schema_uid] = probe
                pseudonym = self._mint_unused_pseudonym(pseudonym_factory, probe, taken)
                if pseudonym is None:
                    # The factory mints none for this schema, which leaves the
                    # item with the pseudonym it has rather than with none.
                    continue
                item.pseudonym = pseudonym
                changed += 1
            return changed

    def _mint_unused_pseudonym(
        self,
        pseudonym_factory: PseudonymFactoryInterface,
        item: Item,
        taken: set[str],
    ) -> str | None:
        """A pseudonym for an item of this schema that the dataset is not using.

        The factory is asked with an item that has nothing in it, as it is when
        one is created and the pseudonym is minted before anything has been
        written into it. None where it mints none for the schema.

        A pseudonym is minted out of enough randomness that answering with one
        already in use does not happen. A factory that keeps doing so is minting
        from what it is asked with rather than from chance, and one dataset item
        cannot be told from another here — so it says so rather than handing out
        a pseudonym something else is already using.
        """
        for _ in range(self.PSEUDONYM_MINT_ATTEMPTS):
            pseudonym = pseudonym_factory.create_pseudonym(item)
            if pseudonym is None:
                return None
            if pseudonym not in taken:
                taken.add(pseudonym)
                return pseudonym
        raise ValueError(
            "The pseudonym factory keeps answering with pseudonyms that are "
            "already in use. A dataset it mints for cannot be given a new set "
            "of pseudonyms this way."
        )

    def pseudonymize_identifiers(
        self, dataset_uid: UUID, session: Session | None = None
    ) -> int:
        """Overwrite the identifier of every item that has a pseudonym with it,
        and clear the external identifier of every item in the dataset.

        The opposite of :py:meth:`clear_pseudonyms`. An item without a
        pseudonym, or already known by it, keeps its identifier and is not
        counted. The external identifier, such as the id of an image where it
        was imported from, is cleared on every item, as it leads back to what
        the item was imported as. An item without one can no longer be read
        from where it was imported from, such as an image viewed or downloaded
        from there. There is no way back.

        Returns how many identifiers were replaced.
        """
        with self._database_service.get_session(session) as session:
            self._schema_service.assert_can_change(
                self._database_service.get_dataset(session, dataset_uid), session
            )
            items = list(
                self._database_service.get_items_in_dataset(session, dataset_uid)
            )
            unchanged = {
                (item.schema_uid, item.identifier): item
                for item in items
                if item.pseudonym is None or item.identifier == item.pseudonym
            }
            replaced = 0
            for item in items:
                pseudonym = item.pseudonym
                if pseudonym is None or item.identifier == pseudonym:
                    continue
                holder = unchanged.get((item.schema_uid, pseudonym))
                if holder is not None and holder.uid != item.uid:
                    raise NotAllowedActionError(
                        f"Cannot give {item.identifier!r} the identifier "
                        f"{pseudonym!r}: {holder.identifier!r} is already "
                        f"known by it, and an identifier stands for one item "
                        f"in this dataset."
                    )
                item.identifier = pseudonym
                replaced += 1
            for item in items:
                item.external_identifier = None
            return replaced

    def private_attribute_summary(
        self, dataset_uid: UUID, session: Session | None = None
    ) -> PrivateAttributeSummary:
        """What private attributes the dataset and its items hold, by schema.

        One entry per item schema and attribute schema, named by their display
        names. No value is read: this is shown to say what removing them would
        delete without showing what they say.
        """
        with self._database_service.get_session(session) as session:
            root = self._schema_service.root_of_dataset(dataset_uid, session)
            rows = self._database_service.get_private_attribute_schemas_in_dataset(
                session, dataset_uid
            )
            kinds = [
                PrivateAttributeKind(
                    owner=self._private_attribute_owner_name(root, item_schema_uid),
                    attribute=self._private_attribute_name(root, attribute_schema_uid),
                )
                for item_schema_uid, attribute_schema_uid in rows
            ]
            kinds.sort(key=lambda kind: (kind.owner, kind.attribute))
            return PrivateAttributeSummary(attributes=kinds)

    @staticmethod
    def _private_attribute_owner_name(
        root: RootSchemaIndex, item_schema_uid: UUID | None
    ) -> str:
        if item_schema_uid is None:
            return root.dataset.display_name
        item_schema = root.items.get(item_schema_uid)
        return item_schema.display_name if item_schema else str(item_schema_uid)

    @staticmethod
    def _private_attribute_name(
        root: RootSchemaIndex, attribute_schema_uid: UUID
    ) -> str:
        attribute_schema = root.private_attributes.get(attribute_schema_uid)
        return (
            attribute_schema.display_name
            if attribute_schema
            else str(attribute_schema_uid)
        )

    def remove_private_attributes(
        self, dataset_uid: UUID, session: Session | None = None
    ) -> PrivateAttributeSummary:
        """Delete every private attribute of the dataset and of its items.

        Private attributes are what an item was imported with that is never
        written into a bundle, such as the report a diagnosis was read from.
        Removing them leaves the dataset holding only what can go out. The
        project's own private attributes are not touched. There is no way back.

        Returns what was removed, as :py:meth:`private_attribute_summary`
        counted it.
        """
        with self._database_service.get_session(session) as session:
            removed = self.private_attribute_summary(dataset_uid, session)
            for attribute in self._database_service.get_private_attributes_in_dataset(
                session, dataset_uid
            ).all():
                session.delete(attribute)
            return removed

    def move_to_parent(
        self,
        item: UUID | Item | DatabaseItem,
        target_parent_uid: UUID,
        session: Session | None = None,
    ) -> AnyItem:
        """Move an item to another parent, keeping the item itself.

        Unlike ``copy``, nothing is duplicated: the same item, with its
        attributes, private attributes and identifier, ends up under
        ``target_parent_uid``. Used where the data is right but sits on the
        wrong parent — an observation registered against the wrong specimen.
        """
        with self._database_service.get_session(session) as session:
            moved = self._database_service.get_item(session, item)
            if moved.locked:
                raise NotAllowedActionError(
                    f"Cannot move {moved.identifier}: its batch is locked."
                )
            self._schema_service.assert_can_change(moved, session)
            root = self._schema_service.root_of(moved, session)
            item_schema = root.items[moved.schema_uid]
            parents = self._validate_target_parents(
                root, item_schema, [target_parent_uid], session
            )
            parent = parents[0]
            # Read before the move, and for the parent it is leaving as well as
            # the one it is going to: validating the moved item validates the
            # other side of the relations it holds, and after the move the
            # parent it left is not one of them. An image parked on the case
            # and moved onto the slide it is of makes that slide valid; a slide
            # whose only image is moved away stops being valid, and nothing
            # else would ever say so.
            left_behind = self._holders_of(moved, session)
            touched_items = [moved, parent, *left_behind]
            was_valid = {
                touched.uid: self._validation_service.item_is_valid_for_now(
                    touched, session
                )
                for touched in touched_items
            }
            if isinstance(moved, DatabaseObservation):
                moved.sample = self._database_service.get_sample(session, parent.uid)
                moved.image = None
                moved.annotation = None
            elif isinstance(moved, DatabaseAnnotation):
                moved.image = self._database_service.get_image(session, parent.uid)
            elif isinstance(moved, DatabaseSample):
                moved.parents = {self._database_service.get_sample(session, parent.uid)}
            elif isinstance(moved, DatabaseImage):
                moved.samples = {self._database_service.get_sample(session, parent.uid)}
            else:
                raise TypeError(f"Unknown item type {type(moved).__name__}.")
            self._validation_service.validate_item_relations(moved, session)
            for item_left in left_behind:
                self._validation_service.validate_item_relations(item_left, session)
            for touched in touched_items:
                self._review_service.item_validity_changed(
                    touched.uid,
                    was_valid[touched.uid],
                    self._validation_service.item_is_valid_for_now(touched, session),
                    session=session,
                )
            return moved.model

    def create_sample_for_image(
        self,
        image_uid: UUID,
        hierarchy_layout_uid: UUID,
        parent_uid: UUID,
        identifier: str | None = None,
        mappable_values: Mapping[str, str] | None = None,
        session: Session | None = None,
    ) -> AnyItem:
        """Make a sample for a parked image under ``parent_uid``, and move the
        image onto it.

        For a scan the laboratory never registered: an image parked for want
        of a sample to be on has nowhere to be moved to until somebody makes
        one. What sample, under what, and filled from which of the image's
        attributes is the layout's `SampleForImageLayout`, so a tree offers it
        only where its application says the sample can be made from the image.

        One step rather than a create and then a move: a sample made and left
        empty, because the move after it failed, is a sample nobody scanned
        that the laboratory never registered either.

        Parameters
        ----------
        image_uid: UUID
            The parked image.
        hierarchy_layout_uid: UUID
            The layout the image was dropped in, which says what to make.
        parent_uid: UUID
            What the image was dropped on, which the sample hangs under. Has to
            be in the item the image is parked on.
        identifier: str | None
            Identifier of the sample. The image's own where not given, which
            for an image parked for want of its sample is usually the sample's.
        mappable_values: Mapping[str, str] | None
            Values to give the sample in place of those taken from the image,
            by the tag of the sample's attribute. Only for the attributes the
            layout fills from the image.

        Raises
        ------
        NotAllowedActionError
            Where the image is not parked, its batch is locked, the layout does
            not make a sample for it, or the identifier is taken.
        ValueError
            Where the parent is of the wrong schema or outside the item the
            image is parked on, or a value is given for an attribute the layout
            does not fill.
        """
        with self._database_service.get_session(session) as session:
            image = self._database_service.get_item(session, image_uid)
            if not isinstance(image, DatabaseImage):
                raise NotAllowedActionError(f"{image.identifier} is not an image.")
            if image.locked:
                raise NotAllowedActionError(
                    f"Cannot make a sample for {image.identifier}: its batch is locked."
                )
            self._schema_service.assert_can_change(image, session)
            root = self._schema_service.root_of(image, session)
            layout = root.get_hierarchy_layout(hierarchy_layout_uid)
            if layout is None:
                raise NotFoundError(
                    f"Hierarchy layout {hierarchy_layout_uid} not found"
                )
            level = next(
                (
                    level
                    for level in layout.levels
                    if level.schema_uid == image.schema_uid
                ),
                None,
            )
            made = level.sample_for_image if level is not None else None
            if made is None:
                raise NotAllowedActionError(
                    f"Layout {layout.name} does not make a sample for "
                    f"{image.identifier}."
                )
            holder = self._parked_on(image, root)
            if holder is None:
                raise NotAllowedActionError(
                    f"{image.identifier} is not parked, so it has a sample to be on."
                )
            parent = self._database_service.get_item(session, parent_uid)
            if parent.schema_uid != made.parent_schema_uid:
                raise ValueError(
                    f"A sample for {image.identifier} is made under a "
                    f"{root.items[made.parent_schema_uid].display_name}, not under "
                    f"{parent.identifier}."
                )
            # Only within the item the image is parked on: that is what the
            # import could place it in, and a scan of one case put on a slide of
            # another is a mistake that no validation would catch afterwards.
            if (
                self._database_service.get_ancestor(parent, {holder.schema_uid})
                is not holder
            ):
                raise ValueError(
                    f"{parent.identifier} is not in {holder.identifier}, where "
                    f"{image.identifier} is parked."
                )
            unknown = set(mappable_values or {}) - set(made.mappable_values)
            if unknown:
                raise ValueError(
                    f"Layout {layout.name} fills no attribute {sorted(unknown)} of "
                    "the sample from the image."
                )
            identifier = (identifier or "").strip() or image.identifier
            sample_schema = root.items[made.sample_schema_uid]
            # Asked here, since adding an item under an identifier that is taken
            # hands back the item that has it: the image would be put on a
            # sample the laboratory registered, which is the opposite of what
            # was asked for.
            if (
                self._database_service.get_optional_item_by_identifier(
                    session, identifier, sample_schema, image.dataset_uid
                )
                is not None
            ):
                raise NotAllowedActionError(
                    f"There is already a {sample_schema.display_name} {identifier}."
                )
            sample = self.create(
                sample_schema,
                image.batch_uid,
                target_parent_uids=[parent.uid],
                identifier=identifier,
                session=session,
                name=image.name,
                mappable_values={
                    **self._values_from_image(image, made),
                    **(mappable_values or {}),
                },
            )
            if sample is None:
                raise NotFoundError(f"Failed to make a sample for {image.identifier}")
            self.move_to_parent(image, sample.uid, session=session)
            return self._database_service.get_item(session, sample.uid).model

    def _parked_on(
        self, image: DatabaseImage, root: RootSchemaIndex
    ) -> DatabaseSample | None:
        """What the image is parked on, None where it is on a sample of its
        own.

        Parked is hanging under nothing but what an orphan relation names: an
        image on a slide as well as on the case is on a slide."""
        schema = root.items[image.schema_uid]
        if not isinstance(schema, ImageSchema):
            return None
        holder_schema_uids = {
            relation.sample_uid for relation in schema.samples if relation.orphan
        }
        samples = list(image.samples)
        if len(samples) != 1 or samples[0].schema_uid not in holder_schema_uids:
            return None
        return samples[0]

    @staticmethod
    def _values_from_image(
        image: DatabaseImage, made: SampleForImageLayout
    ) -> dict[str, str]:
        """What the image says for each attribute the sample is filled from.

        Left out where the image says nothing, rather than given empty: an
        empty value is a value for mapping to fail on."""
        by_tag = {
            attribute.tag: attribute.model
            for attribute in chain(image.attributes, image.private_attributes)
        }
        values: dict[str, str] = {}
        for sample_tag, image_tag in made.mappable_values.items():
            attribute = by_tag.get(image_tag)
            if attribute is None:
                continue
            value = attribute.value
            text = value if isinstance(value, str) else attribute.display_value
            if text is not None and text.strip() != "":
                values[sample_tag] = text.strip()
        return values

    @staticmethod
    def _holders_of(item: DatabaseItem, session: Session) -> list[DatabaseItem]:
        """What holds an item, before something else does.

        Read per type, as the move itself is: a sample is held by its parents,
        an image by its samples, and an observation or an annotation by the one
        thing it is on.
        """
        if isinstance(item, DatabaseObservation):
            held_by = (item.sample, item.image, item.annotation)
        elif isinstance(item, DatabaseAnnotation):
            held_by = (item.image,)
        elif isinstance(item, DatabaseSample):
            held_by = tuple(item.parents)
        elif isinstance(item, DatabaseImage):
            held_by = tuple(item.samples)
        else:
            held_by = ()
        return [holder for holder in held_by if holder is not None]

    def move_attribute(
        self,
        source_item_uid: UUID,
        attribute_tag: str,
        target_item_uid: UUID,
        session: Session | None = None,
    ) -> None:
        """Swap a single attribute value between two existing items.

        ``attribute_tag`` may be a top-level tag or a compound
        ``parent.child`` tag pointing at an ObjectAttribute child. See
        :py:meth:`move_attribute_value` for a place inside a list.

        Only swaps: an item to swap with has to exist already. Creating one
        here used to be supported, but it produced an item with none of the
        source's other attributes — for a diagnosis, everything except the code
        being dragged. Moving the whole item to the other parent is what that
        case actually wants, so use :py:meth:`move_to_parent` for it.
        """
        path = attribute_tag.split(".")
        self.move_attribute_value(
            source_item_uid, path, target_item_uid, path, session=session
        )

    def move_attribute_value(
        self,
        source_item_uid: UUID,
        source_path: Sequence[str | int],
        target_item_uid: UUID,
        target_path: Sequence[str | int],
        session: Session | None = None,
    ) -> None:
        """Move the value at a place on an item to a place on an existing item,
        the same one or another: swapped with the value there, or, where there
        is none, such as past the last of a list, moved there.

        A place is the tag of an attribute of the item, then the tags and list
        positions down to the value, such as ``["statement", "diagnoses", 2]``.
        Both places hold attributes of the same schema; a whole attribute of
        the item is swapped only with the same attribute of an item of the
        same schema. See :py:meth:`AttributeService.move_attribute_value`.
        """
        with self._database_service.get_session(session) as session:
            source = self._database_service.get_item(session, source_item_uid)
            if source is None:
                raise ValueError(f"Source item {source_item_uid} not found")
            target = self._database_service.get_item(session, target_item_uid)
            if target is None:
                raise ValueError(f"Target item {target_item_uid} not found")
            self._schema_service.assert_can_change(source, session)
            self._schema_service.assert_can_change(target, session)
            if (
                len(source_path) == 1
                and len(target_path) == 1
                and target.schema_uid != source.schema_uid
            ):
                raise ValueError(
                    f"Cannot swap attribute between items of different "
                    f"schemas (source {source.schema_uid}, target "
                    f"{target.schema_uid})"
                )
            items = [source] if source is target else [source, target]

            # Read before the move, and for both ends: a value moved off one
            # item and onto the other can make the one it lands on valid and
            # leave the one it left invalid, which is the whole point of moving
            # it. Whichever way it goes, both have to say so.
            was_valid = {
                item.uid: self._validation_service.item_is_valid_for_now(item, session)
                for item in items
            }

            self._attribute_service.move_attribute_value(
                source, source_path, target, target_path, session
            )

            for item in items:
                self._validation_service.validate_item_attributes(item, session)
            for item in items:
                self._review_service.item_validity_changed(
                    item.uid,
                    was_valid[item.uid],
                    self._validation_service.item_is_valid_for_now(item, session),
                    session=session,
                )

    def _validate_touched(
        self,
        touched: Iterable[DatabaseItem],
        session: Session,
        valid_before: Mapping[UUID, bool] | None = None,
    ) -> None:
        """Re-validate every item whose ``selected`` flipped during a
        cascade so ``valid_relations`` reflects the new graph, and report what
        that did to what is open on it.

        Everything here has just crossed into or out of the project, which is
        one of the two ways of dealing with something that is not valid: an
        item taken out holds its unit back no longer, and one put back answers
        for itself again.

        Validating them re-validates what is next to them too. Where
        ``valid_before`` says how those stood before, an item next to the
        change that is still in the project and has crossed between valid and
        not is reported as well: a case left without its only specimen, say,
        because the curator chose to keep the case.
        """
        touched = list(touched)
        touched_uids = {touched_item.uid for touched_item in touched}
        for touched_item in touched:
            self._validation_service.validate_item_relations(touched_item, session)
            if not touched_item.selected:
                self._review_service.item_became_valid(
                    touched_item.uid, session=session
                )
            else:
                self._review_service.item_validity_changed(
                    touched_item.uid,
                    was_valid=True,
                    is_valid=self._validation_service.item_is_valid_for_now(
                        touched_item, session
                    ),
                    session=session,
                )
        for neighbour_uid, was_valid in (valid_before or {}).items():
            if neighbour_uid in touched_uids:
                continue
            neighbour = self._database_service.get_optional_item(session, neighbour_uid)
            if neighbour is None or not neighbour.selected:
                continue
            self._review_service.item_validity_changed(
                neighbour_uid,
                was_valid=was_valid,
                is_valid=self._validation_service.item_is_valid_for_now(
                    neighbour, session
                ),
                session=session,
            )

    def _mappers_for_item(
        self, item: AnyItem, session: Session
    ) -> list[DatabaseMapper]:
        """Resolve the mappers from every group on the item's batch's project.

        Used by ``add()`` when no explicit mapper list is supplied (e.g.
        the ``POST /api/items/add`` route, which has no batch context of
        its own). Returns ``[]`` for items without a batch.
        """
        if item.batch_uid is None:
            return []
        batch = self._database_service.get_batch(session, item.batch_uid)
        return [
            mapper for group in batch.project.mapper_groups for mapper in group.mappers
        ]

    def _validate_target_parents(
        self,
        root: RootSchemaIndex,
        item_schema: ItemSchema,
        parent_uids: Sequence[UUID],
        session: Session,
    ) -> list[AnyItem]:
        """Validate parent UIDs against schema constraints and return their
        Pydantic models. Shared by ``create`` and ``copy`` so the rules
        ``allowed parent schemas``, per-schema parent cardinality and the
        structural single-parent cap for Observation/Annotation are enforced
        consistently before any write hits the DB.
        """
        if len(parent_uids) > 1 and isinstance(
            item_schema, (ObservationSchema, AnnotationSchema)
        ):
            raise ValueError(
                f"{type(item_schema).__name__} only supports a single parent, "
                f"got {len(parent_uids)}"
            )
        parent_schema_caps = root.parent_schema_caps(item_schema)
        parents: list[AnyItem] = []
        count_by_parent_schema: dict[UUID, int] = {}
        for parent_uid in parent_uids:
            parent_db = self._database_service.get_item(session, parent_uid)
            if parent_db.schema_uid not in parent_schema_caps:
                raise ValueError(
                    f"Parent item {parent_uid} has schema "
                    f"{parent_db.schema_uid}, which is not an allowed "
                    f"parent schema for {item_schema.name}"
                )
            count_by_parent_schema[parent_db.schema_uid] = (
                count_by_parent_schema.get(parent_db.schema_uid, 0) + 1
            )
            cap = parent_schema_caps[parent_db.schema_uid]
            if cap is not None and count_by_parent_schema[parent_db.schema_uid] > cap:
                raise ValueError(
                    f"Schema '{item_schema.name}' allows at most {cap} "
                    f"parent(s) of schema {parent_db.schema_uid}, got "
                    f"{count_by_parent_schema[parent_db.schema_uid]}"
                )
            parents.append(parent_db.model)
        return parents

    @staticmethod
    def _replace_parent_relations(item: AnyItem, parents: Sequence[Item]) -> None:
        """Drop any inherited relations on ``item`` and install ``parents``
        on the per-type relation field. Used by ``copy`` to ensure the new
        item lives only under the supplied parents instead of inheriting
        the source's parent/child set when ``add_item`` writes it.
        """
        if isinstance(item, Sample):
            item.parents = {}
            item.children = {}
            item.images = {}
            item.observations = {}
            for parent in parents:
                item.parents.setdefault(parent.schema_uid, []).append(parent.uid)
        elif isinstance(item, Image):
            item.samples = {}
            item.annotations = {}
            item.observations = {}
            for parent in parents:
                item.samples.setdefault(parent.schema_uid, []).append(parent.uid)
        elif isinstance(item, Annotation):
            item.image = None
            item.observations = {}
            if parents:
                item.image = (parents[0].schema_uid, parents[0].uid)
        elif isinstance(item, Observation):
            item.sample = None
            item.image = None
            item.annotation = None
            if parents:
                parent = parents[0]
                if isinstance(parent, Sample):
                    item.sample = (parent.schema_uid, parent.uid)
                elif isinstance(parent, Image):
                    item.image = (parent.schema_uid, parent.uid)
                elif isinstance(parent, Annotation):
                    item.annotation = (parent.schema_uid, parent.uid)

    def _build_new_item_model(
        self,
        item_schema: ItemSchema,
        dataset_uid: UUID,
        batch_uid: UUID,
        parents: Sequence[Item],
    ) -> AnyItem:
        """Construct an unsaved Pydantic ``AnyItem`` for ``item_schema`` with
        relation fields populated from ``parents``. Identifier and name are
        left blank for the factory to fill in.
        """
        attributes = {
            tag: self._attribute_service.empty_attribute_from_schema(schema)
            for tag, schema in item_schema.attributes.items()
        }
        private_attributes = {
            tag: self._attribute_service.empty_attribute_from_schema(schema)
            for tag, schema in item_schema.private_attributes.items()
        }
        if isinstance(item_schema, SampleSchema):
            parents_dict: dict[UUID, list[UUID]] = {}
            for parent in parents:
                parents_dict.setdefault(parent.schema_uid, []).append(parent.uid)
            return Sample(
                uid=uuid.UUID(int=0),
                identifier="",
                dataset_uid=dataset_uid,
                schema_uid=item_schema.uid,
                batch_uid=batch_uid,
                attributes=attributes,
                private_attributes=private_attributes,
                parents=parents_dict,
            )
        if isinstance(item_schema, ImageSchema):
            samples_dict: dict[UUID, list[UUID]] = {}
            for parent in parents:
                samples_dict.setdefault(parent.schema_uid, []).append(parent.uid)
            return Image(
                uid=uuid.UUID(int=0),
                identifier="",
                dataset_uid=dataset_uid,
                schema_uid=item_schema.uid,
                batch_uid=batch_uid,
                attributes=attributes,
                private_attributes=private_attributes,
                format=ImageFormat.OTHER_WSI,
                samples=samples_dict,
            )
        if isinstance(item_schema, AnnotationSchema):
            return Annotation(
                uid=uuid.UUID(int=0),
                identifier="",
                dataset_uid=dataset_uid,
                schema_uid=item_schema.uid,
                batch_uid=batch_uid,
                attributes=attributes,
                private_attributes=private_attributes,
                image=(parents[0].schema_uid, parents[0].uid) if parents else None,
            )
        if isinstance(item_schema, ObservationSchema):
            sample_ref = image_ref = annotation_ref = None
            if parents:
                parent = parents[0]
                if isinstance(parent, Sample):
                    sample_ref = (parent.schema_uid, parent.uid)
                elif isinstance(parent, Image):
                    image_ref = (parent.schema_uid, parent.uid)
                elif isinstance(parent, Annotation):
                    annotation_ref = (parent.schema_uid, parent.uid)
            return Observation(
                uid=uuid.UUID(int=0),
                identifier="",
                dataset_uid=dataset_uid,
                schema_uid=item_schema.uid,
                batch_uid=batch_uid,
                attributes=attributes,
                private_attributes=private_attributes,
                sample=sample_ref,
                image=image_ref,
                annotation=annotation_ref,
            )
        raise TypeError(f"Unknown item schema {type(item_schema).__name__}.")

    def _resolve_identifier(
        self,
        can_change: bool,
        root: RootSchemaIndex,
        item: Item,
        supplied: str | None,
    ) -> str:
        if supplied is not None:
            return supplied
        factory = self._item_naming_factory
        if factory is not None and can_change:
            return factory.create_identifier(item)
        # No factory wired: include a short uuid suffix so repeated creates
        # don't collide with ``add()``'s identifier-based dedup and silently
        # merge into the first "New X".
        schema = root.items.get(item.schema_uid)
        suffix = uuid.uuid4().hex[:8]
        if schema is None:
            return f"New item ({suffix})"
        return f"New {schema.display_name} ({suffix})"

    def _resolve_name(self, can_change: bool, item: Item) -> str | None:
        # Not asked for a root the application cannot name items on, as it
        # would read the item against a schema it was not written for.
        factory = self._item_naming_factory
        if factory is None or not can_change:
            return None
        return factory.create_name(item)

    def _reject_pseudonym_in_use(
        self, item: Item, unit: AddUnit | None, session: Session
    ) -> None:
        """Refuse to store an item under a pseudonym another item of its schema
        already holds in the dataset.

        Said here rather than left to the unique constraint so that what is
        wrong names both items instead of arriving as an IntegrityError.
        """
        if item.pseudonym is None:
            return
        key = (item.dataset_uid, item.schema_uid, item.pseudonym)
        if unit is not None:
            holder = unit.existing_pseudonyms.get(key)
        else:
            holder = self._database_service.get_items_by_pseudonym(session, [item]).get(
                key
            )
        if holder is None or holder.uid == item.uid:
            return
        # The holder goes to the log and not into the refusal, which is
        # stored on the failed search item and handed to every client.
        self._logger.error(
            f"Pseudonym {item.pseudonym!r} of {item.identifier!r} is already "
            f"held by {holder.identifier!r} ({holder.uid})."
        )
        raise NotAllowedActionError(
            f"Pseudonym {item.pseudonym!r} is already held by another item of "
            f"the same kind in this dataset, so {item.identifier!r} cannot be "
            f"stored under it. A pseudonym stands for one item and for nothing "
            f"else."
        )

    def _resolve_pseudonym(self, can_change: bool, item: Item) -> str | None:
        # Not minted for a root the application cannot mint pseudonyms on, as
        # for an application that mints none: the item is created without one.
        factory = self._pseudonym_factory
        if factory is None or not can_change:
            return None
        return factory.create_pseudonym(item)

    def _select_item(
        self,
        item: UUID | Item | DatabaseItem,
        value: bool,
        session: Session,
        scope: CascadeScope = FULL_SCOPE,
    ) -> CascadeOutcome:
        """Select or deselect ``item`` with what follows it within ``scope``,
        and return every item that flipped.

        Refused, with nothing flipped, if any of them is locked: what a locked
        batch holds is what its bundle holds, and a cascade reaching into one
        would change that as surely as a request naming one of its items.
        Nothing here undoes the curation marks a refused cascade set; the
        session the refusal is raised through is rolled back with them.
        """
        item = self._database_service.get_item(session, item)
        if value:
            outcome = self._selection_cascade.select(item, session, scope)
        else:
            outcome = self._selection_cascade.deselect(item, session, scope)
        self._refuse_locked(outcome, value, [item])
        return outcome

    def _selection_result(
        self, outcome: CascadeOutcome, dry_run: bool, session: Session
    ) -> ItemSelectResult:
        """What a selection changed, and what it left selected but short of
        its relations: among the items that changed and what they are related
        to, since a change reaches no further than one relation."""
        steps = outcome.steps
        changed = [self._selection_change(step) for step in steps]
        kept_out = [self._selection_change(step) for step in outcome.kept_out]
        left_invalid: dict[UUID, SelectionChange] = {}
        for step in steps:
            candidates = [(step.item, step.direction)] + [
                (neighbour, self._selection_cascade.direction(step.item, neighbour))
                for neighbour in self._selection_cascade.neighbours(step.item)
            ]
            for candidate, direction in candidates:
                if candidate.uid in left_invalid or not candidate.selected:
                    continue
                if not all(
                    result.satisfied
                    for result in self._validation_service.relation_results(
                        candidate, session
                    )
                ):
                    left_invalid[candidate.uid] = self._selection_change(
                        CascadeStep(candidate, direction)
                    )
        return ItemSelectResult(
            changed=changed,
            kept_out=kept_out,
            left_invalid=list(left_invalid.values()),
            dry_run=dry_run,
        )

    @staticmethod
    def _selection_change(step: CascadeStep) -> SelectionChange:
        return SelectionChange(
            uid=step.item.uid,
            identifier=step.item.identifier,
            schema_uid=step.item.schema_uid,
            item_value_type=step.item.item_value_type,
            selected=step.item.selected,
            direction=step.direction,
            overrode_curation=step.overrode_curation,
        )

    def _get_for_schema(
        self,
        session: Session,
        item_schema_uid: UUID,
        dataset_uid: UUID,
        batch_uid: UUID | None = None,
        start: int | None = None,
        size: int | None = None,
        identifier_filter: str | None = None,
        pseudonym_mode: bool = False,
        attribute_filters: Sequence[AttributeFilter] | None = None,
        relation_filters: Iterable[RelationFilter] | None = None,
        tag_filter: Iterable[UUID] | None = None,
        sorting: Iterable[ColumnSort] | None = None,
        selected: bool | None = None,
        validity: ItemValidity | None = None,
        review_status: ReviewStatus | None = None,
        status_filter: Iterable[ImageStatus] | None = None,
        load_relations: bool = False,
        uids: Collection[UUID] | None = None,
    ) -> Iterable[DatabaseItem]:
        root = self._schema_service.root_of_dataset(dataset_uid, session)
        item_schema = root.items.get(item_schema_uid)
        if item_schema is None:
            raise NotFoundError(f"Item schema {item_schema_uid} not found")
        # Built once for the query rather than once for each row: whether a
        # schema is one the import leaves short is a fact about the schema and
        # the batch, and the rows answer the rest of it themselves.
        pending_expression = self._validation_service.pending_expression(
            root, item_schema
        )
        if isinstance(item_schema, SampleSchema):
            items = self._database_service.get_samples(
                session,
                item_schema,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                tag_filter,
                relation_filters,
                sorting,
                selected,
                validity=validity,
                pending_expression=pending_expression,
                review_status=review_status,
                uids=uids,
                load_relations=load_relations,
            )
        elif isinstance(item_schema, ImageSchema):
            items = self._database_service.get_images(
                session,
                item_schema,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                tag_filter,
                relation_filters,
                sorting,
                selected,
                validity=validity,
                pending_expression=pending_expression,
                review_status=review_status,
                uids=uids,
                status_filter=status_filter,
                load_relations=load_relations,
            )
        elif isinstance(item_schema, AnnotationSchema):
            items = self._database_service.get_annotations(
                session,
                item_schema,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                tag_filter,
                relation_filters,
                sorting,
                selected,
                validity=validity,
                pending_expression=pending_expression,
                review_status=review_status,
                uids=uids,
                load_relations=load_relations,
            )
        elif isinstance(item_schema, ObservationSchema):
            items = self._database_service.get_observations(
                session,
                item_schema,
                dataset_uid,
                batch_uid,
                start,
                size,
                identifier_filter,
                pseudonym_mode,
                attribute_filters,
                tag_filter,
                relation_filters,
                sorting,
                selected,
                validity=validity,
                pending_expression=pending_expression,
                review_status=review_status,
                uids=uids,
                load_relations=load_relations,
            )
        else:
            raise TypeError(f"Unknown item type {item_schema}.")

        return items
