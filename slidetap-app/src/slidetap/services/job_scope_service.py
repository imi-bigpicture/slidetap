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

"""The project and batch a background job is for."""

from collections.abc import Iterable, Mapping, Sequence
from itertools import batched
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from slidetap.database import (
    DatabaseBatch,
    DatabaseItem,
    DatabaseMetadataSearchItem,
)
from slidetap.model import JobScope
from slidetap.services.database_service import DatabaseService

SCOPE_CHUNK = 5000
"""How many uids one query looks up, well below the bound parameters Postgres
takes in one query."""


class JobScopeService:
    """Finds the project and batch of jobs from what they were queued with."""

    def __init__(self, database_service: DatabaseService):
        self._database_service = database_service

    def get_scopes(self, args: Sequence[Mapping[str, Any]]) -> list[JobScope]:
        """The project and batch of each job, from what it was queued with.

        A job is placed by the first of these it has: an image, a metadata
        search item, a batch, a project. One with none of them, or naming one
        that is gone, has neither. Each kind is looked up in a query per
        :data:`SCOPE_CHUNK` jobs.
        """
        image_uids = self._uids(args, "image_uid")
        search_item_uids = self._uids(args, "search_item_uid")
        with self._database_service.get_session() as session:
            image_batches = self._batches_of(session, DatabaseItem, image_uids)
            search_item_batches = self._batches_of(
                session, DatabaseMetadataSearchItem, search_item_uids
            )
            batch_uids = (
                set(self._uids(args, "batch_uid"))
                | set(image_batches.values())
                | set(search_item_batches.values())
            )
            projects = self._projects_of(session, batch_uids)
        scopes: list[JobScope] = []
        for job_args in args:
            image_uid = self._uid(job_args, "image_uid")
            search_item_uid = self._uid(job_args, "search_item_uid")
            batch_uid = (
                (image_batches.get(image_uid) if image_uid else None)
                or (
                    search_item_batches.get(search_item_uid)
                    if search_item_uid
                    else None
                )
                or self._uid(job_args, "batch_uid")
            )
            if batch_uid is not None:
                scopes.append(
                    JobScope(project_uid=projects.get(batch_uid), batch_uid=batch_uid)
                )
                continue
            project_uid = self._uid(job_args, "project_uid") or self._uid(
                job_args, "project_id"
            )
            scopes.append(JobScope(project_uid=project_uid))
        return scopes

    @staticmethod
    def _batches_of(
        session: Session,
        table: type[DatabaseItem] | type[DatabaseMetadataSearchItem],
        uids: Iterable[UUID],
    ) -> dict[UUID, UUID]:
        """The batch of each of the items or search items that is there."""
        batches: dict[UUID, UUID] = {}
        for chunk in batched(set(uids), SCOPE_CHUNK):
            rows = session.execute(
                select(table.uid, table.batch_uid).where(table.uid.in_(chunk))
            )
            batches.update({uid: batch_uid for uid, batch_uid in rows})
        return batches

    @staticmethod
    def _projects_of(session: Session, batch_uids: Iterable[UUID]) -> dict[UUID, UUID]:
        """The project of each of the batches that is there."""
        projects: dict[UUID, UUID] = {}
        for chunk in batched(set(batch_uids), SCOPE_CHUNK):
            rows = session.execute(
                select(DatabaseBatch.uid, DatabaseBatch.project_uid).where(
                    DatabaseBatch.uid.in_(chunk)
                )
            )
            projects.update({uid: project_uid for uid, project_uid in rows})
        return projects

    @classmethod
    def _uids(cls, args: Iterable[Mapping[str, Any]], key: str) -> list[UUID]:
        return [
            uid for job_args in args if (uid := cls._uid(job_args, key)) is not None
        ]

    @staticmethod
    def _uid(args: Mapping[str, Any], key: str) -> UUID | None:
        value = args.get(key)
        if value is None:
            return None
        try:
            return UUID(str(value))
        except ValueError:
            return None
