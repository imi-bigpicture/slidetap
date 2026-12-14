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

"""Service for accessing mappers and mapping items."""

import logging
import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from re import Pattern
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import Row, func, select
from sqlalchemy.orm import Session

from slidetap.database import (
    DatabaseAttribute,
    DatabaseCodeAttribute,
    DatabaseMapper,
    DatabaseMapperGroup,
    DatabaseMappingItem,
)
from slidetap.database.item import DatabaseItem
from slidetap.external_interfaces import MapperInjectorInterface
from slidetap.model import (
    AnyAttribute,
    Attribute,
    AttributeSchema,
    BatchStatus,
    CodeAttribute,
    CodeSuggestion,
    ListAttribute,
    Mapper,
    MapperGroup,
    MappingItem,
    NotAllowedActionError,
    ObjectAttribute,
    RejectedValues,
    UnionAttribute,
    UnmappedValue,
    UnmappedValueRemap,
)
from slidetap.model.batch_status import REMAPPABLE_BATCH_STATUSES
from slidetap.model.mapper import MapperCreate, MappingItemCreate
from slidetap.services.attribute_service import AttributeService
from slidetap.services.database_service import DatabaseService
from slidetap.services.review_service import ReviewService
from slidetap.services.schema_service import ChangeSubject, SchemaService
from slidetap.services.validation_service import ValidationService

MAX_MAPPING_EXPRESSION_LENGTH = 128
"""The longest mapping expression that is accepted from a user, as long as the
expression column holds."""

_REPETITION = r"(?:[*+]|\{\d*,\d*\})"
"""A quantifier that can repeat more than once: ``*``, ``+`` or ``{m,n}``."""

_NESTED_REPETITION = re.compile(
    rf"\((?:[^()\\]|\\.)*{_REPETITION}(?:[^()\\]|\\.)*\){_REPETITION}"
)
"""A group without groups inside it that holds a repetition and is repeated."""


@dataclass
class MapperCache:
    """Mapper reads held for the length of one import.

    Which mappers apply to an attribute schema, and which mapping items a
    mapper holds, are the same answer for every attribute of every result in
    an import, so asking per attribute is a query per attribute -- and a query
    while a result is being stored writes the result out, which is what stops
    its rows going out in batches.

    Primed, it answers from whole mapping items held in memory, so the ordering
    a resolve depends on is read off their live ``hits`` and stays what it
    would have been. Unprimed, every lookup falls through to the query it
    replaces, so nothing depends on a caller having primed it.

    What it holds are rows of the session it was primed from, so it lasts as
    long as that session and no longer. Kept across sessions -- one per batch
    rather than one per result, say -- every read of it past the first raises
    ``DetachedInstanceError``.
    """

    mappers_for_root: dict[UUID, list[DatabaseMapper]] = field(default_factory=dict)
    """The mappers of an attribute schema, by that schema's uid."""

    items_by_mapper: dict[UUID, list[DatabaseMappingItem]] = field(default_factory=dict)
    """A mapper's mapping items, hits-ordered as first read. Membership is also
    what says a mapper has been primed."""

    count_hits: bool = True
    """Whether a value mapped counts as a hit of its mapping item. Not when
    mapping again what was counted when it was first mapped."""

    indexes: dict[UUID, "MapperIndex"] = field(default_factory=dict)
    """The mapping items of a primed mapper by what they are looked up by,
    made on the first lookup. A mapper is primed once, so the items an index
    is made of do not change after."""

    def index(self, mapper_uid: UUID) -> "MapperIndex":
        """The index of the items of a primed mapper."""
        index = self.indexes.get(mapper_uid)
        if index is None:
            index = MapperIndex.of(self.items_by_mapper[mapper_uid])
            self.indexes[mapper_uid] = index
        return index


@dataclass
class MapperIndex:
    """The mapping items of a mapper by literal and by expression, and those
    that are regular expressions, so that a lookup reads only the items it can
    match rather than every item of the mapper."""

    by_literal: dict[str, list[DatabaseMappingItem]]
    by_expression: dict[str, DatabaseMappingItem]
    regex: list[DatabaseMappingItem]

    @classmethod
    def of(cls, items: Iterable[DatabaseMappingItem]) -> "MapperIndex":
        index = cls(by_literal={}, by_expression={}, regex=[])
        for item in items:
            index.by_expression[item.expression] = item
            if item.literal is None:
                index.regex.append(item)
            else:
                index.by_literal.setdefault(item.literal, []).append(item)
        return index


class MapperService:
    """Mapper service should be used to interface with mappers."""

    def __init__(
        self,
        attribute_service: AttributeService,
        validation_service: ValidationService,
        schema_service: SchemaService,
        database_service: DatabaseService,
        review_service: ReviewService,
        mapper_injector: MapperInjectorInterface | None = None,
    ):
        """Create the mapper service."""
        self._attribute_service = attribute_service
        self._validation_service = validation_service
        self._schema_service = schema_service
        self._database_service = database_service
        self._review_service = review_service
        self._mapper_injector = mapper_injector
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def _remappable(self, subject: ChangeSubject, session: Session) -> bool:
        """Tell whether what something was mapped to follows a mapping that
        changes.

        Not where the project cannot be changed, nor where it was exported,
        which keeps what went out as it was. An attribute row of no project
        follows the mapping.

        Parameters
        ----------
        subject: ChangeSubject
            The project, or a dataset, batch, item, or attribute row of one.
        session: Session
            The session to look up the project in.

        Returns
        -------
        bool
            Whether what was mapped follows the mapping.
        """
        project = self._schema_service.project_of(subject, session)
        if project is None:
            return True
        return (
            self._schema_service.can_change(project, session)
            and not project.was_exported
        )

    def assign_families(self) -> None:
        """Give the mappers stored before mappers had a family the family of the
        root their attribute is in.

        Not known to the database migration that added the column, as the
        roots are the plugin's. A mapper of an attribute no provided root has
        is left without one.
        """
        with self._database_service.get_session() as session:
            for mapper in self._database_service.get_mappers_without_family(session):
                family_uid = self._schema_service.family_of_attribute(
                    mapper.attribute_schema_uid
                )
                if family_uid is not None:
                    mapper.family_uid = family_uid

    def _orphan_of_name(self, session: Session, name: str) -> DatabaseMapper | None:
        """A mapper of this name that is in no family, as its attribute is one
        no provided root has: the same mapper, asked for under the uids its
        model was regenerated with since it was stored, by an application
        that provides no earlier version of its root to tell its family by."""
        return next(
            (
                mapper
                for mapper in self._database_service.get_mappers_without_family(session)
                if mapper.name == name
                and not self._schema_service.has_attribute(mapper.attribute_schema_uid)
            ),
            None,
        )

    def forget_mapping_items(
        self, session: Session, root_attribute_schema_uid: UUID, removed: set[UUID]
    ) -> None:
        """Remove mapping items, and what refers to them.

        The attributes they mapped, at the top or nested in the values of the
        root attribute, keep what they were mapped to.

        Parameters
        ----------
        session: Session
            The session to remove them in.
        root_attribute_schema_uid: UUID
            The root attribute schema of the mapper of the mapping items.
        removed: set[UUID]
            The uids of the mapping items to remove.
        """
        for row in session.scalars(
            select(DatabaseAttribute).where(
                DatabaseAttribute.schema_uid == root_attribute_schema_uid
            )
        ):
            if row.mapping_item_uid in removed:
                row.mapping_item_uid = None
            cleared = row.model.without_mapping_items(removed.__contains__)
            for key in ("original_value", "updated_value", "mapped_value"):
                if getattr(cleared, key) != getattr(row, key):
                    setattr(row, key, getattr(cleared, key))
        session.flush()
        for uid in removed:
            mapping = session.get(DatabaseMappingItem, uid)
            if mapping is not None:
                session.delete(mapping)

    def inject_mappers(self) -> None:
        """Store the mapper groups, mappers, and mapping items of the plugin's
        mapper injector, if it has one.

        Existing ones of the same names are kept, and a mapping expression
        given twice for a mapper is stored once.
        """
        if self._mapper_injector is None:
            return
        injected_expressions: set[tuple[UUID, str]] = set()
        with self._database_service.get_session() as session:
            for group, mappers in self._mapper_injector.inject():
                group = self.get_or_create_mapper_group(
                    group.name, group.default_enabled, session=session
                )
                group_mappers = []
                for mapper, items in mappers:
                    mapper = self.get_or_create_mapper(
                        mapper.name,
                        mapper.attribute_schema_uid,
                        mapper.root_attribute_schema_uid,
                        session=session,
                    )
                    group_mappers.append(mapper)
                    # Read at once rather than asked for one expression at a
                    # time, as a sheet can hold tens of thousands.
                    existing = {
                        mapping.expression: mapping
                        for mapping in self._database_service.get_mappings_for_mapper(
                            session, mapper.uid
                        )
                    }
                    changed: set[UUID] = set()
                    for item in items:
                        if (mapper.uid, item.expression) in injected_expressions:
                            self._logger.warning(
                                f"Duplicate mapping expression {item.expression!r} "
                                f"for mapper {mapper.name}; keeping the first and "
                                f"skipping the duplicate."
                            )
                            continue
                        injected_expressions.add((mapper.uid, item.expression))
                        mapping, stored = self._store_mapping(
                            session,
                            mapper.uid,
                            item.expression,
                            item.attribute,
                            existing.get(item.expression),
                        )
                        if stored == "changed":
                            changed.add(mapping.uid)
                    session.flush()
                    if changed:
                        self._logger.info(
                            f"Updated what {len(changed)} mappings of mapper "
                            f"{mapper.name} map to, as the sheet gives them "
                            f"other attributes."
                        )
                    # What the changed mappings mapped is mapped again once
                    # they are all stored, rather than once per mapping.
                    self._reapply_mapping_items(session, mapper.uid, changed)
                session.flush()
                self.add_mappers_to_group(group, group_mappers, session=session)

    @staticmethod
    @lru_cache(1000)
    def create_pattern(pattern: str) -> Pattern:
        return re.compile(pattern)

    @staticmethod
    def validate_expression(expression: str) -> None:
        """Check that a mapping expression can be matched safely.

        An expression is refused if it is longer than
        ``MAX_MAPPING_EXPRESSION_LENGTH``, if it does not compile, or if it
        repeats a group that itself holds a repetition, such as ``(a+)+``.
        Such a nested repetition can take exponential time to fail a match.
        The check of nested repetitions looks at groups without groups inside
        them, so it catches the common forms rather than every one.

        Parameters
        ----------
        expression: str
            The expression to check.

        Raises
        ------
        ValueError
            Saying why the expression is refused.
        """
        if len(expression) > MAX_MAPPING_EXPRESSION_LENGTH:
            raise ValueError(
                f"Mapping expression is {len(expression)} characters long, at most "
                f"{MAX_MAPPING_EXPRESSION_LENGTH} are allowed."
            )
        try:
            re.compile(expression)
        except re.error as exception:
            raise ValueError(
                f"Mapping expression {expression!r} is not a valid regular "
                f"expression: {exception}"
            ) from exception
        if _NESTED_REPETITION.search(expression) is not None:
            raise ValueError(
                f"Mapping expression {expression!r} repeats a group that holds a "
                "repetition, which can make matching take exponential time."
            )

    def get_all_mapper_groups(
        self, session: Session | None = None
    ) -> Sequence[MapperGroup]:
        with self._database_service.get_session(session) as session:
            groups = self._database_service.get_mapper_groups(
                session, load_relations=True
            )
            return [group.model for group in groups]

    def get_or_create_mapper_group(
        self,
        name: str,
        default_enabled: bool,
        session: Session | None = None,
    ) -> MapperGroup:
        with self._database_service.get_session(session) as session:
            existing_group = self._database_service.get_mapper_group_by_name(
                session, name
            )
            if existing_group is not None:
                return existing_group.model
            group = self._database_service.add_mapper_group(
                session, name, default_enabled
            )
            return group.model

    def add_mappers_to_group(
        self,
        group: MapperGroup,
        mappers: Iterable[Mapper],
        session: Session | None = None,
    ) -> MapperGroup:
        with self._database_service.get_session(session) as session:
            database_group = self._database_service.get_mapper_group(session, group.uid)
            for mapper in mappers:
                self._logger.debug(f"Adding mapper {mapper.uid} to group {group.uid}")
                database_mapper = self._database_service.get_mapper(session, mapper.uid)
                if database_mapper not in database_group.mappers:
                    database_group.mappers.add(database_mapper)
            return database_group.model

    def set_mappers_in_group(
        self,
        group_uid: UUID,
        mapper_uids: Iterable[UUID],
        session: Session | None = None,
    ) -> MapperGroup | None:
        """Replace the mappers of a group with the given mappers.

        Returns None if there is no group with the given uid, or if any of the
        given mappers does not exist.
        """
        with self._database_service.get_session(session) as session:
            database_group = self._database_service.get_optional_mapper_group(
                session, group_uid
            )
            if database_group is None:
                return None
            mappers = set()
            for mapper_uid in mapper_uids:
                mapper = self._database_service.get_optional_mapper(session, mapper_uid)
                if mapper is None:
                    return None
                mappers.add(mapper)
            database_group.mappers = mappers
            session.flush()
            return database_group.model

    def get_or_create_mapper(
        self,
        name: str,
        attribute_schema: UUID | AttributeSchema,
        root_attribute_schema: UUID | AttributeSchema | None = None,
        session: Session | None = None,
    ) -> Mapper:
        if isinstance(attribute_schema, AttributeSchema):
            attribute_schema = attribute_schema.uid
        if isinstance(root_attribute_schema, AttributeSchema):
            root_attribute_schema = root_attribute_schema.uid
        if root_attribute_schema is None:
            root_attribute_schema = attribute_schema
        with self._database_service.get_session(session) as session:
            # What a mapper is for is the schemas it maps, which is what the
            # table is unique on; its name is what it is called. Ask by what it
            # is first: a mapper renamed since it was injected is then found and
            # renamed, rather than inserted a second time for the same schemas,
            # which the constraint rejects.
            existing_mapper = self._database_service.get_mapper_for_schemas(
                session, attribute_schema, root_attribute_schema
            )
            if existing_mapper is not None:
                existing_mapper.name = name
                return existing_mapper.model
            # Nothing maps these schemas yet. A mapper of this name in the
            # family of the attribute is then the same mapper asked for under
            # other uids: regenerated with its model, or moved to another
            # version of the root by a migration. Names are unique within a
            # family, so it is the one.
            family_uid = self._schema_service.family_of_attribute(attribute_schema)
            existing_mapper = (
                self._database_service.get_mapper_by_name(session, name, family_uid)
                if family_uid is not None
                else None
            )
            if existing_mapper is None:
                existing_mapper = self._orphan_of_name(session, name)
            if existing_mapper is not None and self._schema_service.has_attribute(
                existing_mapper.attribute_schema_uid
            ):
                # Still mapping what a provided root has: moving it would take
                # its mappings from the projects on that root.
                raise ValueError(
                    f"Mapper '{name}' maps attribute "
                    f"{existing_mapper.attribute_schema_uid}, which a provided "
                    f"root still has, and cannot also map {attribute_schema}. "
                    f"Two mappers of one family cannot share a name."
                )
            if existing_mapper is not None:
                existing_mapper.family_uid = family_uid
                self._logger.warning(
                    f"Mapper '{existing_mapper.name}' was injected for attribute "
                    f"{attribute_schema} under root attribute "
                    f"{root_attribute_schema}, and is stored for "
                    f"{existing_mapper.attribute_schema_uid} under "
                    f"{existing_mapper.root_attribute_schema_uid}. Moving it to "
                    f"the attribute it is now injected for."
                )
                existing_mapper.attribute_schema_uid = attribute_schema
                existing_mapper.root_attribute_schema_uid = root_attribute_schema
                return existing_mapper.model
            mapper = self._create_mapper(
                session, name, attribute_schema, root_attribute_schema
            )
            return mapper.model

    def get_or_create_mapping(
        self,
        mapper_uid: UUID,
        expression: str,
        attribute: AnyAttribute,
        apply: bool = False,
        session: Session | None = None,
    ) -> MappingItem:
        """The mapping of the expression in the mapper, created if there is none.

        An existing mapping given another attribute is updated to it, as what
        injects the mapping, such as a mapping sheet, is where it is kept: a
        sheet that corrects what an expression maps to is otherwise ignored for
        as long as the mapping exists. Its hits are kept, and the attributes it
        has mapped are mapped again with it.

        The sheet wins: a mapping it defines that was edited in the client is
        set back to what the sheet says the next time the sheet is injected.
        """
        with self._database_service.get_session(session) as session:
            mapping, stored = self._store_mapping(
                session,
                mapper_uid,
                expression,
                attribute,
                self._database_service.get_optional_mapping_for_expression(
                    session, mapper_uid, expression
                ),
            )
            session.flush()
            if stored == "changed":
                # Applied again to what it has mapped already, whether or not
                # asked to apply new mappings: the value they hold is the one
                # the sheet has now corrected.
                self._reapply_mapping_items(session, mapper_uid, {mapping.uid})
            elif stored == "created" and apply:
                self._apply_mapping_item_to_all_attributes(session, mapper_uid, mapping)
            return mapping.model

    def _store_mapping(
        self,
        session: Session,
        mapper_uid: UUID,
        expression: str,
        attribute: AnyAttribute,
        existing_mapping: DatabaseMappingItem | None,
    ) -> tuple[DatabaseMappingItem, Literal["created", "changed", "unchanged"]]:
        """Store what the expression of the mapper maps to.

        Returns the mapping, and whether it was created, was an existing one
        given another attribute, which has to be applied again to what it has
        mapped, or was left as it was. Not flushed, which is left to the caller
        storing a sheet of them.

        Parameters
        ----------
        existing_mapping: DatabaseMappingItem | None
            The stored mapping of the expression, if there is one.
        """
        if existing_mapping is None:
            self._attribute_service.set_display_value(attribute)
            mapping = self._database_service.add_mapping(
                session, mapper_uid, expression, attribute
            )
            return mapping, "created"
        if self._mapping_content(existing_mapping.attribute) == (
            self._mapping_content(attribute)
        ):
            return existing_mapping, "unchanged"
        self._attribute_service.set_display_value(attribute)
        existing_mapping.update(expression, attribute)
        return existing_mapping, "changed"

    def _reapply_mapping_items(
        self, session: Session, mapper_uid: UUID, mapping_uids: Collection[UUID]
    ) -> None:
        """Map again what the mapping items have mapped, as what they map to has
        changed.

        Only the attribute rows that name one of them are read, rather than
        every row the mapper could map, and they are all mapped again in one
        pass, from mapping items held in memory. The expressions are the same
        as before, so what the mappings match is too: what one of them did not
        map has nothing to take from its change.
        """
        if not mapping_uids:
            return
        mapper = self._database_service.get_mapper(session, mapper_uid)
        projects = self._database_service.get_projects_of_attributes(
            session, mapper.root_attribute_schema_uid
        )
        editable = {
            project_uid: self._remappable(
                self._database_service.get_project(session, project_uid), session
            )
            for project_uid in set(projects.values())
        }
        # Not the projects that cannot be changed or were exported, which keep
        # what they were mapped to.
        row_uids = [
            uid
            for uid in self._database_service.get_attribute_uids_mapped_by(
                session, mapper.root_attribute_schema_uid, mapping_uids
            )
            if uid not in projects or editable[projects[uid]]
        ]
        self._logger.info(
            f"Mapping {len(row_uids)} attributes again with {len(mapping_uids)} "
            f"changed mappings of mapper {mapper.name}."
        )
        if not row_uids:
            return
        cache = MapperCache(
            mappers_for_root={mapper.root_attribute_schema_uid: [mapper]},
            items_by_mapper={
                mapper.uid: list(
                    self._database_service.get_mapping_items_for_mappers(
                        session, [mapper.uid]
                    )
                )
            },
            # Counted when they were first mapped.
            count_hits=False,
        )
        for start in range(0, len(row_uids), self.REAPPLY_CHUNK):
            self._reapply_to_rows(
                session,
                mapper,
                self._database_service.get_attributes_with_values(
                    session, row_uids[start : start + self.REAPPLY_CHUNK]
                ),
                cache,
            )

    REAPPLY_CHUNK = 1000
    """How many attribute rows are mapped again at a time, which is how many
    are held in the session at once."""

    def _reapply_to_rows(
        self,
        session: Session,
        mapper: DatabaseMapper,
        rows: Sequence[DatabaseAttribute],
        cache: MapperCache,
    ) -> None:
        """Map the rows again with the mapper, and write down what changed."""
        changed: list[DatabaseAttribute] = []
        with session.no_autoflush:
            for row in rows:
                # Nor what a locked batch holds, which is what its bundle holds.
                if row.locked:
                    continue
                mapped = self._apply_mappers_to_root_attribute(
                    session, [mapper], row.model, validate=False, cache=cache
                )
                if (
                    mapped.mapped_value == row.mapped_value
                    and mapped.mapping_item_uid == row.mapping_item_uid
                ):
                    continue
                row.mapped_value = mapped.mapped_value
                row.mapping_item_uid = mapped.mapping_item_uid
                row.display_value = mapped.display_value
                changed.append(row)
        if not changed:
            return
        # What they had waiting for a mapping is replaced in one statement,
        # rather than in one per row.
        self._database_service.delete_unmapped_values_of(
            session, [row.uid for row in changed]
        )
        for row in changed:
            self._database_service.record_unmapped_values(row, session, replacing=False)
            self._validation_service.validate_attribute(row, session)
        session.flush()
        for row in rows:
            session.expunge(row)

    _NOT_MAPPED_CONTENT = frozenset(
        {"uid", "valid", "displayValue", "mappingItemUid", "rejected"}
    )
    """What an attribute holds that is not what a mapping maps to: the uids are
    made anew each time a sheet is read, and the rest is derived or is about
    the attribute rather than its value."""

    @classmethod
    def _mapping_content(cls, attribute: AnyAttribute) -> Any:
        """What a mapping attribute maps to, to compare two of them by."""
        return cls._without_keys(
            attribute.model_dump(mode="json", by_alias=True),
            cls._NOT_MAPPED_CONTENT,
        )

    @classmethod
    def _without_keys(cls, value: Any, keys: frozenset[str]) -> Any:
        if isinstance(value, dict):
            return {
                key: cls._without_keys(item, keys)
                for key, item in value.items()
                if key not in keys
            }
        if isinstance(value, list):
            return [cls._without_keys(item, keys) for item in value]
        return value

    def get_mappers(self) -> Iterable[Mapper]:
        with self._database_service.get_session() as session:
            mappers = session.scalars(select(DatabaseMapper))
            return [mapper.model for mapper in mappers]

    def get_mapper(self, mapper_uid: UUID) -> Mapper | None:
        with self._database_service.get_session() as session:
            mapper = self._database_service.get_optional_mapper(session, mapper_uid)
            return mapper.model if mapper is not None else None

    def get_mapping(self, mapping_uid: UUID) -> MappingItem | None:
        with self._database_service.get_session() as session:
            mapping = self._database_service.get_optional_mapping(session, mapping_uid)
            return mapping.model if mapping is not None else None

    def get_mappings_for_mapper(self, mapper_uid: UUID) -> Sequence[MappingItem]:
        with self._database_service.get_session() as session:
            mappings = self._database_service.get_mappings_for_mapper(
                session, mapper_uid
            )
            return [mapping.model for mapping in mappings]

    def get_stale_mapping_items(self) -> list[tuple[Mapper, MappingItem]]:
        """The stored mapping items of the plugin's mappers whose expressions
        its mapper injector no longer gives.

        Setting up the mappers adds and updates the mapping items the injector
        gives, but keeps those it no longer gives, so an expression changed
        since stays beside its replacement. A mapping item made by hand for one
        of these mappers is among them too, as nothing stored tells the two
        apart.

        Returns
        -------
        list[tuple[Mapper, MappingItem]]
            Each such mapping item with its mapper, by mapper and expression.
        """
        if self._mapper_injector is None:
            return []
        with self._database_service.get_session() as session:
            # A mapper may be given in more than one group, so what is given for
            # it is gathered before anything is compared.
            given: dict[UUID, tuple[Mapper, set[str]]] = {}
            for _, mappers in self._mapper_injector.inject():
                for mapper, items in mappers:
                    stored = self._database_service.get_mapper_for_schemas(
                        session,
                        mapper.attribute_schema_uid,
                        mapper.root_attribute_schema_uid,
                    )
                    if stored is None:
                        continue
                    _, expressions = given.setdefault(stored.uid, (stored.model, set()))
                    expressions.update(item.expression for item in items)
            return [
                (stored_mapper, mapping.model)
                for stored_mapper, expressions in sorted(
                    given.values(), key=lambda entry: entry[0].name
                )
                for mapping in sorted(
                    self._database_service.get_mappings_for_mapper(
                        session, stored_mapper.uid
                    ),
                    key=lambda mapping: mapping.expression,
                )
                if mapping.expression not in expressions
            ]

    def get_mapping_for_attribute(self, attribute: Attribute) -> MappingItem | None:
        pass

    def search_codes_for_attribute_schema(
        self,
        attribute_schema_uid: UUID,
        query: str,
        limit: int = 20,
    ) -> list[CodeSuggestion]:
        """Suggest Codes for a CodeAttribute schema.

        Combines two sources:

        1. Mapping items belonging to mappers bound to the schema. Each match
           carries the source ``mappable_value`` (e.g. an M-code) and
           ``mapping_item_uid`` so the UI can render the M-code → Code
           relationship.
        2. Previously stored ``CodeAttribute`` values for the same schema, so
           Codes that were entered or edited directly (without ever being the
           target of a mapping) still surface as suggestions.

        The query (case-insensitive substring) is matched against the mapping
        expression, the Code's ``code``, or the Code's ``meaning``. An empty
        query returns the most frequently used mappings first, then arbitrary
        stored Codes up to the limit.
        """
        normalized_query = query.strip().casefold()
        with self._database_service.get_session() as session:
            suggestions: list[CodeSuggestion] = []
            seen_direct: set[tuple[str, str]] = set()

            mappers = session.scalars(
                select(DatabaseMapper).filter_by(
                    attribute_schema_uid=attribute_schema_uid
                )
            ).all()
            if mappers:
                mapper_uids = [mapper.uid for mapper in mappers]
                mapping_items = list(
                    self._database_service.get_mappings_for_mappers(
                        session, mapper_uids
                    )
                )
                for item in mapping_items:
                    attribute_model = item.attribute
                    if not isinstance(attribute_model, CodeAttribute):
                        continue
                    code = attribute_model.value or attribute_model.original_value
                    if code is None:
                        continue

                    match: Literal["code", "meaning", "mappable"] | None = None
                    if (
                        normalized_query == ""
                        or normalized_query in item.expression.casefold()
                    ):
                        match = "mappable"
                    elif normalized_query in code.code.casefold():
                        match = "code"
                    elif code.meaning and normalized_query in code.meaning.casefold():
                        match = "meaning"
                    if match is None:
                        continue

                    if match == "mappable":
                        suggestions.append(
                            CodeSuggestion(
                                code=code,
                                match=match,
                                mappable_value=item.expression,
                                mapping_item_uid=item.uid,
                            )
                        )
                    else:
                        key = (code.code, code.scheme)
                        if key in seen_direct:
                            continue
                        seen_direct.add(key)
                        suggestions.append(CodeSuggestion(code=code, match=match))

                    if len(suggestions) >= limit:
                        return suggestions

            stored_query = select(DatabaseCodeAttribute).filter_by(
                schema_uid=attribute_schema_uid
            )
            if normalized_query:
                pattern = f"%{normalized_query}%"
                stored_query = stored_query.where(
                    func.lower(DatabaseCodeAttribute.display_value).like(pattern)
                )
            # Cap the SQL scan so this stays fast on large tables; the Python
            # loop below stops once we hit `limit` matches.
            stored_query = stored_query.limit(max(limit * 10, 200))

            for db_attr in session.scalars(stored_query):
                code = db_attr.value or db_attr.original_value
                if code is None or code.code == "":
                    continue
                key = (code.code, code.scheme)
                if key in seen_direct:
                    continue

                if normalized_query == "" or normalized_query in code.code.casefold():
                    match_kind: Literal["code", "meaning"] = "code"
                elif code.meaning and normalized_query in code.meaning.casefold():
                    match_kind = "meaning"
                else:
                    continue

                seen_direct.add(key)
                suggestions.append(CodeSuggestion(code=code, match=match_kind))
                if len(suggestions) >= limit:
                    break

            return suggestions

    def create_mapper(self, mapper: MapperCreate) -> Mapper:
        with self._database_service.get_session() as session:
            return self._create_mapper(
                session,
                mapper.name,
                mapper.attribute_schema_uid,
                mapper.attribute_schema_uid,
            ).model

    def create_mapping(self, mapping: MappingItemCreate) -> MappingItem:
        self.validate_expression(mapping.expression)
        with self._database_service.get_session() as session:
            database_mapping = self._database_service.add_mapping(
                session, mapping.mapper_uid, mapping.expression, mapping.attribute
            )
            session.flush()
            self._apply_mapping_item_to_all_attributes(
                session, mapping.mapper_uid, database_mapping
            )
            return database_mapping.model

    def update_mapper(self, mapper: Mapper) -> Mapper:
        with self._database_service.get_session() as session:
            database_mapper = self._database_service.get_mapper(session, mapper.uid)
            database_mapper.name = mapper.name
            return database_mapper.model

    def update_mapping(self, mapping: MappingItem) -> MappingItem:
        self.validate_expression(mapping.expression)
        with self._database_service.get_session() as session:
            database_mapping = self._database_service.get_mapping(session, mapping.uid)
            database_mapping.update(mapping.expression, mapping.attribute)
            self._apply_mapping_item_to_all_attributes(
                session, mapping.mapper_uid, database_mapping
            )
            return database_mapping.model

    def delete_mapper(self, mapper_uid: UUID) -> bool:
        """Delete a mapper and the mappings belonging to it.

        Returns False if there is no mapper with the given uid.
        """
        with self._database_service.get_session() as session:
            mapper = self._database_service.get_optional_mapper(session, mapper_uid)
            if mapper is None:
                return False
            mappings = self._database_service.get_mappings_for_mapper(
                session, mapper_uid
            )
            self._clear_mapping_from_attributes(
                session, [mapping.uid for mapping in mappings]
            )
            for mapping in mappings:
                session.delete(mapping)
            session.flush()
            session.delete(mapper)
            return True

    def delete_mapping(self, mapping_uid: UUID) -> bool:
        """Delete a mapping.

        Returns False if there is no mapping with the given uid.
        """
        with self._database_service.get_session() as session:
            mapping = self._database_service.get_optional_mapping(session, mapping_uid)
            if mapping is None:
                return False
            self._clear_mapping_from_attributes(session, [mapping.uid])
            session.flush()
            session.delete(mapping)
            return True

    def _clear_mapping_from_attributes(
        self, session: Session, mapping_uids: Sequence[UUID]
    ) -> None:
        """Clear the mapped value of the attributes mapped by the given mappings.

        Attributes reference the mapping they were mapped by, so the reference
        has to go before the mapping can be deleted. Only root attributes are
        rows, a nested attribute keeps the reference in the value of its root
        attribute until the item is remapped, which is harmless as it is not a
        foreign key.

        Assigns the columns rather than calling `clear_mapping`, so that a
        locked or read only attribute does not block deleting a mapper. A
        project that cannot be edited, or was exported, keeps what it was
        mapped to, and only loses the reference.
        """
        if len(mapping_uids) == 0:
            return
        attributes = session.scalars(
            select(DatabaseAttribute).where(
                DatabaseAttribute.mapping_item_uid.in_(mapping_uids)
            )
        )
        for attribute in attributes:
            attribute.mapping_item_uid = None
            if not self._remappable(attribute, session):
                continue
            # The mapped value is typed by the attribute type, which the attribute
            # cannot be narrowed to while it is one of a union of attribute types.
            cast(Any, attribute).mapped_value = None
            # Assigning the columns is what lets a locked attribute be freed of
            # a mapping, and it goes around the update that would otherwise say
            # the value is waiting for a mapping again.
            self._database_service.record_unmapped_values(attribute, session)

    def apply_mappers_to_attributes(
        self,
        attributes: Iterable[AnyAttribute],
        project_mappers: Iterable[Mapper | DatabaseMapper | UUID],
        validate: bool = True,
        session: Session | None = None,
        cache: MapperCache | None = None,
    ) -> Iterable[AnyAttribute]:
        with self._database_service.get_session(session) as session:
            yield from self._apply_mappers_to_attributes(
                attributes, project_mappers, validate, session, cache
            )

    def get_unmapped_values(
        self,
        project_uid: UUID,
        batch_uid: UUID | None = None,
        session: Session | None = None,
    ) -> list[UnmappedValue]:
        """The values in a project, or one of its batches, with no mapping.

        Ordered by how many items carry each, since that is the order in which
        adding keys pays: the wording at the top settles the most items.
        """
        with self._database_service.get_session(session) as session:
            counted = self._database_service.unmapped_value_counts(
                session, project_uid, batch_uid
            )
            mappers = self._mappers_by_attribute_schema(project_uid, session)
            return sorted(
                (
                    UnmappedValue(
                        attribute_schema_uid=schema_uid,
                        display_name=self._display_name_of(schema_uid),
                        value=value,
                        items=items,
                        mapper_uid=mappers.get(schema_uid),
                    )
                    for schema_uid, value, items in counted
                ),
                key=lambda unmapped: (-unmapped.items, unmapped.value),
            )

    def _display_name_of(self, attribute_schema_uid: UUID) -> str:
        try:
            return self._schema_service.get_any_attribute(
                attribute_schema_uid
            ).display_name
        except (KeyError, ValueError):
            # A value recorded against a schema this model no longer has still
            # counts: saying which is better than leaving it out of the list.
            return str(attribute_schema_uid)

    def _mappers_by_attribute_schema(
        self, project_uid: UUID, session: Session
    ) -> dict[UUID, UUID]:
        """Which mapper a key would be added to, for each attribute schema.

        Only the mappers the project's groups bring, since a key added to a
        mapper the project does not use would resolve nothing here.
        """
        project = self._database_service.get_project(session, project_uid)
        return {
            mapper.attribute_schema_uid: mapper.uid
            for group in project.mapper_groups
            for mapper in group.mappers
        }

    def prime_cache(
        self,
        session: Session,
        cache: MapperCache,
        attribute_schema_uids: Iterable[UUID],
        mappers_to_use: Iterable[Mapper | DatabaseMapper | UUID],
    ) -> None:
        """Read what mapping the given attribute schemas needs, in two queries.

        Called before storing a group so that mapping it asks the database for
        nothing: what is not primed is fetched where it is needed, and where it
        is needed is between one item and the next.
        """
        mapper_uids = [
            mapper if isinstance(mapper, UUID) else mapper.uid
            for mapper in mappers_to_use
        ]
        wanted = [
            uid
            for uid in set(attribute_schema_uids)
            if uid not in cache.mappers_for_root
        ]
        if not wanted or not mapper_uids:
            for uid in wanted:
                cache.mappers_for_root[uid] = []
            return
        for uid in wanted:
            cache.mappers_for_root[uid] = []
        for mapper in self._database_service.get_mappers_for_root_attributes(
            session, wanted, mapper_uids
        ):
            cache.mappers_for_root[mapper.root_attribute_schema_uid].append(mapper)
        unprimed = {
            mapper.uid
            for uid in wanted
            for mapper in cache.mappers_for_root[uid]
            if mapper.uid not in cache.items_by_mapper
        }
        for mapper_uid in unprimed:
            cache.items_by_mapper[mapper_uid] = []
        for item in self._database_service.get_mapping_items_for_mappers(
            session, unprimed
        ):
            cache.items_by_mapper[item.mapper_uid].append(item)

    def _cached_mappers_for_root(
        self,
        session: Session,
        root_attribute_schema_uid: UUID,
        mapper_uids: Sequence[UUID],
        cache: MapperCache | None,
    ) -> Sequence[DatabaseMapper]:
        """The mappers that apply, from the cache when it holds them."""
        if cache is None:
            return self._database_service.get_mappers_for_root_attribute(
                session, root_attribute_schema_uid, mapper_uids
            ).all()
        if root_attribute_schema_uid not in cache.mappers_for_root:
            cache.mappers_for_root[root_attribute_schema_uid] = list(
                self._database_service.get_mappers_for_root_attribute(
                    session, root_attribute_schema_uid, mapper_uids
                ).all()
            )
        return cache.mappers_for_root[root_attribute_schema_uid]

    def _cached_regex_items(
        self, session: Session, mapper_uid: UUID, cache: MapperCache | None
    ) -> Iterable[Row[str, int, UUID] | DatabaseMappingItem]:
        """The mapper's regex-shaped mapping items, hits-ordered.

        Ordered here rather than by the database when the cache holds them,
        since their hits move as they are applied.
        """
        if cache is None or mapper_uid not in cache.items_by_mapper:
            return self._database_service.get_regex_mapping_items(session, mapper_uid)
        return sorted(
            cache.index(mapper_uid).regex, key=lambda item: (-item.hits, item.uid)
        )

    def _cached_literal_item(
        self,
        session: Session,
        mapper_uid: UUID,
        value: str,
        cache: MapperCache | None,
    ) -> Row[str, int, UUID] | DatabaseMappingItem | None:
        """The mapping item whose literal is exactly this value, the most hit
        of them where there is more than one."""
        if cache is None or mapper_uid not in cache.items_by_mapper:
            return self._database_service.get_literal_mapping_candidate(
                session, mapper_uid, value
            )
        candidates = cache.index(mapper_uid).by_literal.get(value)
        if not candidates:
            return None
        return min(candidates, key=lambda item: (-item.hits, item.uid))

    def _cached_mapping_for_expression(
        self,
        session: Session,
        mapper_uid: UUID,
        expression: str,
        cache: MapperCache | None,
    ) -> DatabaseMappingItem:
        """The mapping item for an expression."""
        if cache is not None and mapper_uid in cache.items_by_mapper:
            item = cache.index(mapper_uid).by_expression.get(expression)
            if item is not None:
                return item
        return self._database_service.get_mapping_for_expression(
            session, mapper_uid, expression
        )

    def _apply_mappers_to_attributes(
        self,
        attributes: Iterable[AnyAttribute],
        mappers_to_use: Iterable[Mapper | DatabaseMapper | UUID],
        validate: bool,
        session: Session,
        cache: MapperCache | None = None,
    ) -> Iterable[AnyAttribute]:
        mapper_uids = [
            mapper if isinstance(mapper, UUID) else mapper.uid
            for mapper in mappers_to_use
        ]
        for attribute in attributes:
            mappers = self._cached_mappers_for_root(
                session, attribute.schema_uid, mapper_uids, cache
            )

            attribute = self._apply_mappers_to_root_attribute(
                session, mappers, attribute, validate=validate, cache=cache
            )
            yield attribute

    def _get_mapping_in_mapper_for_value(
        self, mapper: Mapper, value: str, session: Session
    ) -> DatabaseMappingItem | None:
        expression = self._resolve_expression(session, mapper.uid, value)
        if expression is None:
            return None
        return self._get_mapping_for_expression_in_mapper(mapper, expression, session)

    def _get_mapping_for_expression_in_mapper(
        self, mapper: Mapper, expression: str, session: Session
    ) -> DatabaseMappingItem:
        return self._database_service.get_mapping_for_expression(
            session, mapper.uid, expression
        )

    def _create_mapper(
        self,
        session: Session,
        name: str,
        attribute_schema: UUID | AttributeSchema,
        root_attribute_schema: UUID | AttributeSchema | None = None,
    ) -> DatabaseMapper:
        if isinstance(attribute_schema, AttributeSchema):
            attribute_schema = attribute_schema.uid
        if isinstance(root_attribute_schema, AttributeSchema):
            root_attribute_schema = root_attribute_schema.uid
        if root_attribute_schema is None:
            root_attribute_schema = attribute_schema
        return self._database_service.add_mapper(
            session,
            name,
            attribute_schema_uid=attribute_schema,
            root_attribute_schema_uid=root_attribute_schema,
            family_uid=self._schema_service.family_of_attribute(attribute_schema),
        )

    def _apply_mapping_item_to_all_attributes(
        self,
        session: Session,
        mapper_uid: UUID,
        mapping: DatabaseMappingItem,
        validate: bool = True,
    ):
        mapper = self._database_service.get_mapper(session, mapper_uid)
        root_attributes = self._database_service.get_attributes_for_schema(
            session, mapper.root_attribute_schema_uid
        )
        # Not the projects that cannot be edited or were exported, which stay
        # as they are: found for all of them at once rather than per attribute.
        projects = self._database_service.get_projects_of_attributes(
            session, mapper.root_attribute_schema_uid
        )
        editable = {
            project_uid: self._remappable(
                self._database_service.get_project(session, project_uid), session
            )
            for project_uid in set(projects.values())
        }
        for root_attribute in root_attributes:
            project_uid = projects.get(root_attribute.uid)
            if project_uid is not None and not editable[project_uid]:
                continue
            # Nor what a locked batch holds, which is what its bundle holds.
            if root_attribute.locked:
                continue
            mapped = self._apply_mappers_to_root_attribute(
                session, [mapper], root_attribute.model, mapping.expression, False
            )
            if (
                mapped.mapped_value == root_attribute.mapped_value
                and mapped.mapping_item_uid == root_attribute.mapping_item_uid
            ):
                continue
            # Written to the row: what was mapped is the model's, and would
            # otherwise go nowhere.
            root_attribute.mapped_value = mapped.mapped_value
            root_attribute.mapping_item_uid = mapped.mapping_item_uid
            root_attribute.display_value = mapped.display_value
            self._database_service.record_unmapped_values(root_attribute, session)
            if validate:
                self._validation_service.validate_attribute(root_attribute, session)

    @staticmethod
    def _copy_mapped_value(target: AnyAttribute, source: AnyAttribute) -> None:
        """Copy ``source.original_value`` to ``target.mapped_value``.

        Target and source are required to be of the same attribute type, as the
        values of an attribute are of the type of the attribute. A mismatch is
        raised on, rather than silently written as a value of the wrong type.
        """
        if type(target) is not type(source):
            raise TypeError(
                f"Cannot copy mapped value across mismatched attribute types: "
                f"target={type(target).__name__}, source={type(source).__name__}"
            )
        # The attributes are of the same type, and the value of the source is thus of
        # the type of the value of the target, which the target cannot be narrowed to
        # while it is one of a union of attribute types.
        cast(Attribute[Any], target).mapped_value = source.original_value

    def _get_matching_expression(
        self,
        session: Session,
        mapper: DatabaseMapper,
        attribute: Attribute | DatabaseAttribute,
        expression: str | None = None,
        cache: MapperCache | None = None,
    ):
        value = attribute.mappable_value
        if value is None:
            return None
        if expression is not None:
            # Caller is checking one specific expression (applying a single new
            # or edited mapping to every attribute); no index needed.
            pattern = self.create_pattern(expression)
            if pattern.match(value) is None:
                return None
            return expression
        return self._resolve_expression(session, mapper.uid, value, cache)

    def _resolve_expression(
        self,
        session: Session,
        mapper_uid: UUID,
        value: str,
        cache: MapperCache | None = None,
    ) -> str | None:
        """Resolve ``value`` to the winning mapping key for a mapper.

        An exact-literal lookup (index seek on `(mapper_uid, literal)`) plus a
        scan of only the mapper's genuinely regex-shaped expressions, in place
        of a scan over every expression. The winner is whichever candidate
        sorts first under `(hits desc, uid)`, which is exactly the ordering
        `_linear_scan_expression` scans in, so the result is identical to a
        full linear scan.
        """
        if "\n" in value:
            # `$` in an exact `^literal$` key also matches before a trailing
            # newline under re.match ("^X$" matches "X\n"), which an exact
            # string-equality lookup on `literal` would miss. Route any
            # newline-bearing value through the authoritative scan to stay
            # byte-identical to a full linear scan. Pathological for coded
            # values; never on the hot path.
            return self._linear_scan_expression(session, mapper_uid, value)

        candidates: list[Row[str, int, UUID] | DatabaseMappingItem] = []
        exact = self._cached_literal_item(session, mapper_uid, value, cache)
        if exact is not None:
            candidates.append(exact)
        candidates.extend(
            item
            for item in self._cached_regex_items(session, mapper_uid, cache)
            if self.create_pattern(item.expression).match(value) is not None
        )
        if not candidates:
            return None
        winner = min(candidates, key=lambda item: (-item.hits, item.uid))
        return winner.expression

    def _linear_scan_expression(
        self, session: Session, mapper_uid: UUID, value: str
    ) -> str | None:
        """Authoritative fallback: first expression matching ``value`` in the
        mapper's live hits-ordered expression list."""
        return next(
            (
                expression
                for expression in self._database_service.get_mapper_expressions(
                    session, mapper_uid
                )
                if self.create_pattern(expression).match(value)
            ),
            None,
        )

    def _apply_mappers_to_root_attribute(
        self,
        session: Session,
        mappers: Sequence[DatabaseMapper],
        attribute: AnyAttribute,
        expression: str | None = None,
        validate: bool = True,
        cache: MapperCache | None = None,
    ) -> AnyAttribute:

        # An attribute carrying a mappable value of its own is mapped as a
        # whole, and mapping does not descend into it: what it holds, where a
        # mapping gives it anything to hold, comes from that mapping rather
        # than from the mappers. `DatabaseService.unmapped_under` reads the
        # same rule, so what is shown as waiting for a mapping is what mapping
        # would look at. Read off the mappable value alone, refused or not, so
        # that refusing what a mapping made of an attribute does not quietly
        # put the attributes it holds into mapping instead.
        if attribute.mappable_value is not None:
            root_mapper = (
                next(
                    (
                        mapper
                        for mapper in mappers
                        if mapper.root_attribute_schema_uid
                        == mapper.attribute_schema_uid
                    ),
                    None,
                )
                # A refused mappable is out of mapping altogether: re-running
                # the mappers neither replaces what it produced nor revives it.
                if RejectedValues.MAPPABLE not in attribute.rejected
                else None
            )
            if root_mapper is not None:
                matching_expression = self._get_matching_expression(
                    session, root_mapper, attribute, expression, cache
                )
                if matching_expression is not None:
                    mapping = self._cached_mapping_for_expression(
                        session, root_mapper.uid, matching_expression, cache
                    )
                    self._copy_mapped_value(attribute, mapping.attribute)
                    attribute.mapping_item_uid = mapping.uid
                    if cache is None or cache.count_hits:
                        mapping.increment_hits()
        # An attribute holding other attributes maps what it was imported with
        # into its mapped value, leaving the imported one as it came, the same
        # as an attribute mapping a value of its own does. What comes out is
        # the attributes it holds with their mappings applied, since a nested
        # attribute is no row of its own and has nowhere else to be. Where
        # nothing inside it matched, it has no mapped value to speak of and is
        # left saying so.
        elif (
            isinstance(attribute, ListAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_list = [
                self._recursive_mapping(session, mappers, item, cache=cache)
                for item in attribute.original_value
            ]
            attribute.mapped_value = (
                mapped_list if mapped_list != attribute.original_value else None
            )
        elif (
            isinstance(attribute, UnionAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_held = self._recursive_mapping(
                session, mappers, attribute.original_value, cache=cache
            )
            attribute.mapped_value = (
                mapped_held if mapped_held != attribute.original_value else None
            )
        elif (
            isinstance(attribute, ObjectAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_dict = {
                tag: self._recursive_mapping(session, mappers, item, cache=cache)
                for tag, item in attribute.original_value.items()
            }
            attribute.mapped_value = (
                mapped_dict if mapped_dict != attribute.original_value else None
            )
        if validate:
            self._validation_service.validate_attribute(attribute, session)
        self._attribute_service.set_display_value(attribute)
        return attribute

    def _recursive_mapping(
        self,
        session: Session,
        mappers: Sequence[DatabaseMapper],
        attribute: AnyAttribute,
        expression: str | None = None,
        cache: MapperCache | None = None,
    ) -> AnyAttribute:
        """The attribute as the mappers leave it, as an attribute of its own.

        A nested attribute is not a row: it is JSON inside the attribute it is
        nested in, and the very object that column holds. Mapping it where it
        lies would leave the column unchanged as far as the database is
        concerned — what it holds and what it would be told to hold being one
        object — and the mapping would reach no further than memory.
        """
        attribute = attribute.model_copy()
        if attribute.mappable_value is not None:
            matching_mapper = next(
                (
                    mapper
                    for mapper in mappers
                    if mapper.attribute_schema_uid == attribute.schema_uid
                ),
                None,
            )
            if matching_mapper is not None:
                matching_expression = self._get_matching_expression(
                    session, matching_mapper, attribute, expression, cache
                )
                if matching_expression is not None:
                    mapping = self._cached_mapping_for_expression(
                        session, matching_mapper.uid, matching_expression, cache
                    )
                    self._logger.debug(
                        f"Applying mapping {matching_expression} with value "
                        f"{mapping.attribute.original_value} "
                        f"to attribute {attribute.uid}"
                    )
                    if cache is None or cache.count_hits:
                        mapping.increment_hits()
                    self._copy_mapped_value(attribute, mapping.attribute)
                    attribute.mapping_item_uid = mapping.uid
                    attribute.display_value = mapping.attribute.display_value
        # Held attributes are mapped as the root maps them, into the mapped
        # value of the one holding them: each is mapped as a copy, and a copy
        # that is not kept is a mapping lost, such as for a code in a list in
        # an object.
        elif (
            isinstance(attribute, ListAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_list = [
                self._recursive_mapping(session, mappers, item, cache=cache)
                for item in attribute.original_value
            ]
            attribute.mapped_value = (
                mapped_list if mapped_list != attribute.original_value else None
            )
        elif (
            isinstance(attribute, UnionAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_held = self._recursive_mapping(
                session, mappers, attribute.original_value, cache=cache
            )
            attribute.mapped_value = (
                mapped_held if mapped_held != attribute.original_value else None
            )
        elif (
            isinstance(attribute, ObjectAttribute)
            and attribute.original_value is not None
            and RejectedValues.ORIGINAL not in attribute.rejected
        ):
            mapped_dict = {
                tag: self._recursive_mapping(session, mappers, item, cache=cache)
                for tag, item in attribute.original_value.items()
            }
            attribute.mapped_value = (
                mapped_dict if mapped_dict != attribute.original_value else None
            )
        self._attribute_service.set_display_value(attribute)
        return attribute

    def remap_item(self, item_uid: UUID, session: Session | None = None) -> None:
        """Re-apply the project's mappers to one item's attributes."""
        with self._database_service.get_session(session) as session:
            item = self._database_service.get_item(session, item_uid)
            self._schema_service.assert_can_change(item, session)
            project_mappers = self._project_mappers_for_item(item)
            if not project_mappers:
                return
            self._remap_item_attributes(session, item, project_mappers)

    def remap_item_hierarchy(
        self, item_uid: UUID, session: Session | None = None
    ) -> None:
        """Re-apply mappers to the item and all of its descendants
        (child samples, images, annotations, observations)."""
        with self._database_service.get_session(session) as session:
            root = self._database_service.get_item(session, item_uid)
            self._schema_service.assert_can_change(root, session)
            project_mappers = self._project_mappers_for_item(root)
            if not project_mappers:
                return
            for descendant in self._database_service.walk_item_descendants(root):
                self._remap_item_attributes(session, descendant, project_mappers)
                session.commit()

    def remap_batch(self, batch_uid: UUID, session: Session | None = None) -> None:
        """Re-apply mappers to every item in a batch.

        Refuses if the batch is in a transient state (downloading,
        pre/post-processing, storing, searching, deleted).
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch_uid)
            self._schema_service.assert_can_change(batch, session)
            self._require_stable_batch(batch.status, batch_uid)
            project_mappers = self._mappers_in_groups(batch.project.mapper_groups)
            if not project_mappers:
                return
            for item in self._database_service.get_items_in_batch(
                session, batch_uid, load_attributes=True
            ):
                self._remap_item_attributes(session, item, project_mappers)
                session.commit()

    def remap_dataset(self, dataset_uid: UUID, session: Session | None = None) -> None:
        """Re-apply mappers to every item in a dataset. Refuses unless
        every batch in the dataset's owning project is in a stable
        state."""
        with self._database_service.get_session(session) as session:
            dataset = self._database_service.get_dataset(session, dataset_uid)
            project = dataset.project
            if project is None:
                raise NotAllowedActionError(
                    f"Cannot remap dataset {dataset_uid}: no project owns it."
                )
            self._schema_service.assert_can_change(project, session)
            for batch in project.batches:
                self._require_stable_batch(batch.status, batch.uid)
            project_mappers = self._mappers_in_groups(project.mapper_groups)
            if not project_mappers:
                return
            for item in self._database_service.get_items_in_dataset(
                session, dataset_uid, load_attributes=True
            ):
                self._remap_item_attributes(session, item, project_mappers)
                session.commit()

    def remap_unmapped_value(
        self,
        project_uid: UUID,
        attribute_schema_uid: UUID,
        value: str,
        batch_uid: UUID | None = None,
        session: Session | None = None,
    ) -> UnmappedValueRemap:
        """Re-apply the project's mappers to the attributes carrying one value
        with no mapping, as a row of `get_unmapped_values` lists it.

        For a key added after the items were imported, without remapping every
        item for the sake of the ones carrying it. Items in a batch that is
        being processed are left out, as a remap of their batch would refuse
        them, and counted as such.
        """
        with self._database_service.get_session(session) as session:
            project = self._database_service.get_project(session, project_uid)
            project_mappers = self._mappers_in_groups(project.mapper_groups)
            if not project_mappers:
                return UnmappedValueRemap(remapped_items=0, skipped_items=0)
            attributes_by_item: dict[UUID, list[DatabaseAttribute]] = {}
            for attribute in self._database_service.get_attributes_with_unmapped_value(
                session, project_uid, attribute_schema_uid, value, batch_uid
            ):
                if attribute.attribute_item_uid is not None:
                    attributes_by_item.setdefault(
                        attribute.attribute_item_uid, []
                    ).append(attribute)
            remapped = skipped = 0
            for item_uid, attributes in attributes_by_item.items():
                item = self._database_service.get_item(session, item_uid)
                if item.batch.status not in REMAPPABLE_BATCH_STATUSES:
                    skipped += 1
                    continue
                self._remap_item_attributes(session, item, project_mappers, attributes)
                session.commit()
                remapped += 1
            return UnmappedValueRemap(remapped_items=remapped, skipped_items=skipped)

    def _require_stable_batch(self, status: BatchStatus, batch_uid: UUID) -> None:
        if status not in REMAPPABLE_BATCH_STATUSES:
            raise NotAllowedActionError(
                f"Cannot remap batch {batch_uid}: batch is in transient "
                f"status {status.name}."
            )

    def _project_mappers_for_item(self, item: DatabaseItem) -> list[DatabaseMapper]:
        return self._mappers_in_groups(item.batch.project.mapper_groups)

    @staticmethod
    def _mappers_in_groups(
        groups: Iterable[DatabaseMapperGroup],
    ) -> list[DatabaseMapper]:
        """Return the mappers of the groups, each mapper once.

        A mapper can belong to several groups, and a project can use several
        groups, so the same mapper can be reached more than once.
        """
        mappers: dict[UUID, DatabaseMapper] = {}
        for group in groups:
            for mapper in group.mappers:
                mappers.setdefault(mapper.uid, mapper)
        return list(mappers.values())

    def _remap_item_attributes(
        self,
        session: Session,
        item: DatabaseItem,
        project_mappers: Sequence[DatabaseMapper],
        attributes: Iterable[DatabaseAttribute] | None = None,
    ) -> None:
        """Remap the item's attributes, or only the given ones of them."""
        # Read before the remap, and once for the item rather than once per
        # attribute: what is worth recording is the item crossing between valid
        # and not, not that it was validated once for every attribute it has.
        was_valid = self._validation_service.item_is_valid_for_now(item, session)
        for database_attribute in (
            attributes if attributes is not None else item.attributes
        ):
            self._remap_one_attribute(session, database_attribute, project_mappers)
            self._validation_service.validate_item_attributes(item, session=session)
        self._review_service.item_validity_changed(
            item.uid,
            was_valid,
            self._validation_service.item_is_valid_for_now(item, session),
            session=session,
        )

    def _remap_one_attribute(
        self,
        session: Session,
        database_attribute: DatabaseAttribute,
        project_mappers: Sequence[DatabaseMapper],
    ) -> None:
        attribute_model = database_attribute.model
        applicable = self._database_service.get_mappers_for_root_attribute(
            session,
            attribute_model.schema_uid,
            [mapper.uid for mapper in project_mappers],
        ).all()
        if not applicable:
            return
        mapped_attribute = self._apply_mappers_to_root_attribute(
            session, applicable, attribute_model, validate=False
        )
        self._attribute_service.update(
            mapped_attribute, validate=False, session=session
        )
