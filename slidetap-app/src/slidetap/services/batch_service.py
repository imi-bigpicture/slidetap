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

import logging
from collections.abc import Callable, Iterable
from uuid import UUID

from sqlalchemy.orm import Session

from slidetap.application_policy import ApplicationPolicy
from slidetap.database import (
    DatabaseBatch,
    DatabaseImage,
    DatabaseItem,
    DatabaseProject,
)
from slidetap.model import (
    Batch,
    BatchCreate,
    BatchStatus,
    BatchStoringProgress,
    ImageStatus,
    NotAllowedActionError,
    ProjectStatus,
)
from slidetap.model.batch_status import (
    IMAGES_STARTED_BATCH_STATUSES,
    RUNNING_BATCH_STATUSES,
)
from slidetap.services.database_service import DatabaseService, ImagePaths
from slidetap.services.review_service import ReviewService
from slidetap.services.schema_service import SchemaService
from slidetap.services.storage_service import StorageService
from slidetap.services.validation_service import ValidationService
from slidetap.services.verification_service import VerificationService

PRE_PROCESSING_SETTLED = [
    # An image that failed is not going to reach the next status by itself, and
    # waiting for it would leave the batch unfinished for good — which would
    # also keep the case it is under from ever being flagged for somebody to
    # deal with it. It stays in the batch, not valid and raised on, for a
    # person to fetch again or take out of the project.
    ImageStatus.DOWNLOADING_FAILED,
    ImageStatus.PRE_PROCESSING_FAILED,
    ImageStatus.PRE_PROCESSED,
]
"""What an image has to be for the batch to be finished pre-processing it."""


POST_PROCESSING_SETTLED = [
    # An image not pre-processed is pre-processed as it is post-processed, and
    # one that fails to be is settled as at pre-processing.
    ImageStatus.DOWNLOADING_FAILED,
    ImageStatus.PRE_PROCESSING_FAILED,
    ImageStatus.POST_PROCESSING_FAILED,
    ImageStatus.POST_PROCESSED,
]
"""What an image has to be for the batch to be finished post-processing it."""


STORED_BY_BATCH = [
    ImageStatus.POST_PROCESSED,
    ImageStatus.STORING,
    ImageStatus.STORED,
    ImageStatus.STORING_FAILED,
]
"""What a selected image is, from when storing the batch takes it to when it is
done with it."""


class BatchService:
    def __init__(
        self,
        schema_service: SchemaService,
        validation_service: ValidationService,
        database_service: DatabaseService,
        review_service: ReviewService,
        verification_service: VerificationService,
        application_policy: ApplicationPolicy,
    ):
        self._application_policy = application_policy
        self._schema_service = schema_service
        self._validation_service = validation_service
        self._database_service = database_service
        self._review_service = review_service
        self._verification_service = verification_service
        self._logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def create(
        self,
        batch: BatchCreate,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            database_project = self._database_service.get_project(
                session,
                batch.project_uid,
            )
            self._schema_service.assert_can_change(database_project, session)
            database_batch = self._database_service.add_batch(session, batch)
            database_project.batches.add(database_batch)
            if batch.is_default:
                database_project.default_batch_uid = database_batch.uid
            self._handle_project_status(database_project)
            return database_batch.model

    def get(self, uid: UUID, session: Session | None = None) -> Batch:
        with self._database_service.get_session(session) as session:
            return self._database_service.get_batch(session, uid).model

    def get_storing_progress(
        self, uid: UUID, session: Session | None = None
    ) -> BatchStoringProgress:
        """How far storing the images of the batch to the outbox has come.

        Counted over the selected images storing the batch takes, of every
        image schema of the root of its project.

        Raises
        ------
        NotFoundError
            There is no such batch.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, uid)
            root = self._schema_service.root_of(batch.project, session)

            def count(statuses: list[ImageStatus]) -> int:
                return sum(
                    self._database_service.get_item_count(
                        session,
                        image_schema,
                        batch=batch.uid,
                        selected=True,
                        status_filter=statuses,
                    )
                    for image_schema in root.images.values()
                )

            return BatchStoringProgress(
                batch_uid=batch.uid,
                total=count(STORED_BY_BATCH),
                stored=count([ImageStatus.STORED]),
                failed=count([ImageStatus.STORING_FAILED]),
            )

    def get_image_counts(
        self,
        uid: UUID,
        statuses: Iterable[ImageStatus],
        session: Session | None = None,
    ) -> dict[ImageStatus, int]:
        """How many images of the batch are in each of the statuses that any is
        in, in the order given.

        Counted over the selected images of the batch, those it is completed
        with, of every image schema of the root of its project.

        Raises
        ------
        NotFoundError
            There is no such batch.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, uid)
            image_schemas = self._schema_service.root_of(
                batch.project, session
            ).images.values()
            counts = {
                status: sum(
                    self._database_service.get_item_count(
                        session,
                        image_schema,
                        batch=batch.uid,
                        selected=True,
                        status_filter=[status],
                    )
                    for image_schema in image_schemas
                )
                for status in statuses
            }
            return {status: count for status, count in counts.items() if count > 0}

    def assert_can_change(self, uid: UUID, session: Session | None = None) -> None:
        """Refuse a change to the project the batch is of, where it cannot be
        changed.

        Raises
        ------
        ProjectNotEditableError
            If the project cannot be changed, with why.
        """
        with self._database_service.get_session(session) as session:
            self._schema_service.assert_can_change(
                self._database_service.get_batch(session, uid), session
            )

    def get_optional(self, uid: UUID, session: Session | None = None) -> Batch | None:
        with self._database_service.get_session(session) as session:
            database_batch = self._database_service.get_optional_batch(session, uid)
            return database_batch.model if database_batch is not None else None

    def get_all(
        self,
        project_uid: UUID | None = None,
        status: BatchStatus | None = None,
        session: Session | None = None,
    ) -> Iterable[Batch]:
        with self._database_service.get_session(session) as session:
            batches = self._database_service.get_batches(
                session, project_uid, status, load_relations=True
            )
            return [batch.model for batch in batches]

    def update(self, batch: Batch) -> Batch | None:
        with self._database_service.get_session() as session:
            existing_batch = self._database_service.get_optional_batch(
                session,
                batch.uid,
            )
            if existing_batch is None:
                return None
            self._schema_service.assert_can_change(existing_batch, session)
            existing_batch.name = batch.name
            return existing_batch.model

    def delete(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> list[ImagePaths]:
        """Remove everything the batch holds, and then the batch.

        Only a batch marked as deleting, which is what is set before the task
        that calls this is deferred. One transaction: a delete that is
        interrupted leaves the batch as it was, still marked, to be run again.

        An item something in another batch hangs off is not the batch's alone
        to delete. It is handed to the project's default batch, and validated
        again once what hung off it from this batch is gone. The rest goes in
        bulk, dependents first, without the per-item validation a delete would
        only throw away.

        Returns
        -------
        list[ImagePaths]
            Where the files of the deleted images are, for the caller to remove
            once the transaction is committed. Rows without files is a state the
            delete can be run again from; files without rows is not.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.deleting:
                raise NotAllowedActionError(
                    f"Can only delete a {BatchStatus.DELETING.name} batch, "
                    f"was {batch.status.name}"
                )
            batch_uid = batch.uid
            project_uid = batch.project_uid
            default_batch_uid = batch.project.default_batch_uid
            if default_batch_uid is None:
                raise ValueError("Project does not have a default batch uid.")
            if default_batch_uid == batch_uid:
                raise NotAllowedActionError("The default batch cannot be deleted.")
            moved = self._database_service.move_items_held_by_other_batches(
                session, batch_uid, default_batch_uid
            )
            was_valid = {
                uid: self._validation_service.item_is_valid_for_now(uid, session)
                for uid in moved
            }
            image_paths = self._database_service.image_paths_in_batch(
                session, batch_uid
            )
            deleted = self._database_service.delete_items_of_batches(
                session, [batch_uid]
            )
            self._database_service.delete_batch(session, batch_uid)
            # What the session holds about the moved items, and about the
            # project's batches, was read before the rows under them went.
            session.expunge(batch)
            session.expire_all()
            self._validation_service.validate_relations_for(moved, session)
            for uid in moved:
                self._review_service.item_validity_changed(
                    uid,
                    was_valid[uid],
                    self._validation_service.item_is_valid_for_now(uid, session),
                    session=session,
                )
            project = self._database_service.get_project(session, project_uid)
            self._handle_project_status(project)
            self._logger.info(
                f"Deleted batch {batch_uid} with {deleted} items, handing "
                f"{len(moved)} item(s) over to the default batch."
            )
            session.commit()
            return image_paths

    def move_shared_items_to_other_batch(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> int:
        """Hand items another batch hangs off over to that batch.

        Before a batch is searched again, what its last search left is cleared
        out. An item of it can have been picked up by a later batch, though:
        the being a case created is the same being for a case found in the next
        batch, and it is stored once. Deleting it would take that later batch's
        case with it, and the later batch has no reason to be searched again.

        It is handed to a batch that still hangs off it instead. The search
        that follows finds it again by identifier and hangs its new items off
        it, so the item keeps whatever a curator did to it, and the batch it
        moved to keeps working either way.

        Handed to a batch that has started processing images, with nothing
        hanging under it in the project, it is frozen there, as
        :py:meth:`freeze_removed` would have frozen it: out of the project,
        and locked. Put back, it would be an item that batch never processes.
        A search that finds it again asks about it as frozen.

        Returns
        -------
        int
            How many items were handed over.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            batch_uid = batch.uid
            root = self._schema_service.root_of(batch.project, session)
            moved = 0
            for schema in root.items.values():
                items = list(
                    self._database_service.get_items(
                        batch=batch_uid,
                        schema=schema,
                        session=session,
                    )
                )
                for item in items:
                    holders = self._held_by_other_batches(item, batch_uid)
                    if not holders:
                        continue
                    self._hand_over(item, holders, session)
                    moved += 1
            session.commit()
            if moved:
                self._logger.info(
                    f"Handed {moved} item(s) of batch {batch_uid} over to the "
                    "batches hanging off them."
                )
            return moved

    def _hand_over(
        self, item: DatabaseItem, holders: set[DatabaseItem], session: Session
    ) -> None:
        """Hand ``item`` over to a batch of what hangs under it, freezing it
        there if that batch can no longer process it.

        Parameters
        ----------
        item: DatabaseItem
            Item of the batch being searched again.
        holders: set[DatabaseItem]
            What hangs directly under it from other batches.
        session: Session
            Session to use. The caller commits.
        """
        receiving = self._database_service.get_batch(
            session, self._batch_to_hand_over_to(session, holders)
        )
        item.batch_uid = receiving.uid
        if self._freezes_on_hand_over(item, holders, receiving):
            self._logger.info(
                f"Freezing item {item.uid} handed to batch {receiving.uid}, "
                "which has started processing images."
            )
            item.selected = False
            self._database_service.freeze_item(item)

    @staticmethod
    def _freezes_on_hand_over(
        item: DatabaseItem, holders: set[DatabaseItem], receiving: DatabaseBatch
    ) -> bool:
        """Whether ``item`` is frozen when handed to ``receiving``.

        Only when ``receiving`` has started processing images, since a batch
        that has not can still take it into the project, and only when nothing
        under it is in the project, since what is keeps it there. An item
        already frozen is left as it is.

        Parameters
        ----------
        item: DatabaseItem
            Item handed over.
        holders: set[DatabaseItem]
            What hangs directly under it from other batches.
        receiving: DatabaseBatch
            Batch it is handed to.

        Returns
        -------
        bool
            Whether to freeze it.
        """
        started_images = receiving.status in IMAGES_STARTED_BATCH_STATUSES
        held_in_project = any(holder.selected for holder in holders)
        return started_images and not held_in_project and not item.frozen

    def _held_by_other_batches(
        self,
        item: DatabaseItem,
        batch_uid: UUID,
    ) -> set[DatabaseItem]:
        """What hangs directly under ``item`` from outside ``batch_uid``.

        An item something outside the batch hangs off is not the batch's alone
        to delete: a specimen without its being, or an image without its slide,
        is not something the batch it sits in can be left with.
        """
        return {
            child
            for child in self._database_service.get_children(item)
            if child.batch_uid != batch_uid
        }

    def _batch_to_hand_over_to(
        self,
        session: Session,
        holders: set[DatabaseItem],
    ) -> UUID:
        """Which batch an item held from outside is handed to.

        The earliest of the batches hanging off it. Which one is arbitrary when
        several do -- the item is shared either way -- so the oldest is taken to
        keep the choice the same from one run to the next.
        """
        batch_uids = {holder.batch_uid for holder in holders}
        if len(batch_uids) == 1:
            return next(iter(batch_uids))
        return self._database_service.get_earliest_batch(session, batch_uids).uid

    @staticmethod
    def assert_can_search(batch: DatabaseBatch) -> None:
        """Refuse a batch that is past being searched."""
        if not (
            batch.initialized
            or batch.metadata_searching
            or batch.metadata_search_complete
        ):
            raise NotAllowedActionError("Can only search non-started batches")

    def reset(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self.assert_can_search(batch)
            batch.status = BatchStatus.INITIALIZED
            session.commit()
            return batch.model

    def set_as_searching(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.initialized:
                error = (
                    f"Can only set {BatchStatus.INITIALIZED.name} batch as "
                    f"{BatchStatus.METADATA_SEARCHING.name}, was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.METADATA_SEARCHING
            batch.status_message = None
            self._logger.info(f"Batch {batch.uid} set as {batch.status.name}.")
            session.commit()
            return batch.model

    def set_as_search_complete(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.metadata_searching:
                error = (
                    f"Can only set {BatchStatus.METADATA_SEARCHING.name} batch as "
                    f"{BatchStatus.METADATA_SEARCH_COMPLETE.name}, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)

            batch.status = BatchStatus.METADATA_SEARCH_COMPLETE
            self._logger.info(f"Batch {batch.uid} set as {batch.status.name}.")
            session.commit()
            return batch.model

    def set_as_pre_processing(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not self._application_policy.pre_processes_images_separately:
                raise NotAllowedActionError(
                    f"The images of batch {batch.uid} are not pre-processed: "
                    "they are downloaded when they are post-processed."
                )
            if not batch.metadata_search_complete:
                error = (
                    f"Can only set {BatchStatus.METADATA_SEARCH_COMPLETE.name} "
                    f"batch as {BatchStatus.IMAGE_PRE_PROCESSING.name}, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.IMAGE_PRE_PROCESSING
            self._logger.info(f"Batch {batch.uid} set as pre-processing.")
            session.commit()
            return batch.model

    def set_as_pre_processed(
        self,
        batch: UUID | Batch | DatabaseBatch,
        force: bool = False,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.image_pre_processing and not (
                force and batch.image_post_processing
            ):
                error = (
                    f"Can only set {BatchStatus.IMAGE_PRE_PROCESSING.name} batch as "
                    f"{BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE.name}, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE
            # What the import said it would not bring in has now been brought
            # in, so every item held to a lower bar until this moment answers
            # for itself from here on. Nothing happened to any of them, so
            # nothing else would notice: the batch is swept once, here.
            flagged = self._review_service.flag_invalid_review_units(
                batch.project.dataset_uid, batch.uid, session=session
            )
            self._logger.info(
                f"Batch {batch.uid} set as pre-processed, "
                f"with {flagged} review units holding something not valid."
            )
            session.commit()
            return batch.model

    def set_as_post_processed(
        self,
        batch: UUID | Batch | DatabaseBatch,
        force: bool = False,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.image_post_processing:
                error = (
                    f"Can only set {BatchStatus.IMAGE_POST_PROCESSING.name} batch as "
                    f"{BatchStatus.IMAGE_POST_PROCESSING_COMPLETE.name}, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.IMAGE_POST_PROCESSING_COMPLETE
            if not self._application_policy.pre_processes_images_separately:
                # Where the images are not pre-processed, it is now that what
                # the files say has come in, and the items are held to it, as
                # they are on being pre-processed otherwise.
                flagged = self._review_service.flag_invalid_review_units(
                    batch.project.dataset_uid, batch.uid, session=session
                )
                self._logger.info(
                    f"Batch {batch.uid} has {flagged} review units holding "
                    "something not valid."
                )
            self._logger.info(f"Batch {batch.uid} set as post-processed.")
            session.commit()
            return batch.model

    def finish_pre_processing_if_settled(
        self,
        batch_uid: UUID,
        session: Session | None = None,
    ) -> None:
        """Set the batch as pre-processed if no image is still on its way.

        Parameters
        ----------
        batch_uid: UUID
            Batch to finish pre-processing.
        session: Session | None = None
            Session to use.
        """
        self._finish_image_phase_if_settled(
            batch_uid,
            BatchStatus.IMAGE_PRE_PROCESSING,
            PRE_PROCESSING_SETTLED,
            self.set_as_pre_processed,
            session,
        )

    def finish_post_processing_if_settled(
        self,
        batch_uid: UUID,
        session: Session | None = None,
    ) -> None:
        """Set the batch as post-processed if no image is still on its way.

        Parameters
        ----------
        batch_uid: UUID
            Batch to finish post-processing.
        session: Session | None = None
            Session to use.
        """
        self._finish_image_phase_if_settled(
            batch_uid,
            BatchStatus.IMAGE_POST_PROCESSING,
            POST_PROCESSING_SETTLED,
            self.set_as_post_processed,
            session,
        )

    def _finish_image_phase_if_settled(
        self,
        batch_uid: UUID,
        in_progress_status: BatchStatus,
        settled_statuses: Iterable[ImageStatus],
        set_as_finished: Callable[..., Batch],
        session: Session | None,
    ) -> None:
        """Finish the image phase of a batch if no image is still on its way.

        Asked by every image as it settles, and several can settle at once. The
        batch row is locked while its images are looked at, so one of them
        finishes the phase and the others find it already finished. A batch
        that is not in the phase is left alone, which is also what an image
        retried after the batch has moved on finds.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch_for_update(session, batch_uid)
            if batch.status != in_progress_status:
                self._logger.debug(
                    f"Batch {batch_uid} is not {in_progress_status.name} "
                    f"(status={batch.status.name}), leaving it as it is."
                )
                return
            non_settled_image = self._database_service.get_first_image_for_batch(
                session,
                batch_uid=batch_uid,
                exclude_status=settled_statuses,
                selected=True,
            )
            if non_settled_image is not None:
                self._logger.debug(
                    f"Batch {batch_uid} not yet finished {in_progress_status.name}. "
                    f"Image {non_settled_image.uid} has status "
                    f"{non_settled_image.status.name}."
                )
                return
            set_as_finished(batch, session=session)

    def set_as_post_processing(
        self,
        batch: UUID | Batch | DatabaseBatch,
        force: bool = False,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            # Curated from the search on where the images are not pre-processed
            # separately, and from pre-processing on a batch pre-processed,
            # or being so, before the application stopped doing that: its images
            # not pre-processed are then pre-processed as they are
            # post-processed.
            ready = [BatchStatus.IMAGE_PRE_PROCESSING_COMPLETE]
            if not self._application_policy.pre_processes_images_separately:
                ready += [
                    BatchStatus.METADATA_SEARCH_COMPLETE,
                    BatchStatus.IMAGE_PRE_PROCESSING,
                ]
            if batch.status not in ready and not force:
                error = (
                    f"Can only set {' or '.join(status.name for status in ready)} "
                    f"batch as {BatchStatus.IMAGE_POST_PROCESSING.name}, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.IMAGE_POST_PROCESSING
            self._logger.info(f"Batch {batch.uid} set as post-processing.")
            return batch.model

    def set_as_storing(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            # Curated is what a batch is when the project it belongs to is
            # completed, which is what writes the images out; storing again is
            # how an attempt that failed part-way is resumed.
            if batch.status not in (
                BatchStatus.LOCKED,
                BatchStatus.IMAGE_STORING,
            ):
                error = (
                    f"Can only set {BatchStatus.LOCKED.name} or "
                    f"{BatchStatus.IMAGE_STORING.name} batch as "
                    f"{BatchStatus.IMAGE_STORING.name}, was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            if batch.status == BatchStatus.LOCKED and any(
                other.stored_alone for other in batch.project.batches
            ):
                raise NotAllowedActionError(
                    f"Can not store batch {batch.uid} with its project: a batch "
                    "of the project is stored on its own. Store each batch on "
                    "its own."
                )
            if batch.status == BatchStatus.IMAGE_STORING:
                self._retry_failed_to_store(batch, session)
            batch.status = BatchStatus.IMAGE_STORING
            self._logger.info(f"Batch {batch.uid} set as storing.")
            session.commit()
            return batch.model

    def set_as_storing_alone(
        self,
        batch: UUID | Batch | DatabaseBatch,
        shared_item_uids: Iterable[UUID] = (),
        session: Session | None = None,
    ) -> Batch:
        """Start storing a locked batch into a bundle of its own.

        Items of other batches it is exported with (`batch_shared_items`) are
        moved into it and locked; an invalid one refuses the batch. One already
        in another batch stored on its own stays there. After this the batch
        cannot be reopened.

        Refused where a batch of the project is stored with the project, as that
        bundle would name items whose images are in another. Calling it again
        while storing resumes storing.

        Parameters
        ----------
        batch: UUID | Batch | DatabaseBatch
            The batch to store on its own.
        shared_item_uids: Iterable[UUID]
            The items of other batches the batch is exported with.
        session: Session | None = None
            Session to use.

        Raises
        ------
        NotAllowedActionError
            If the batch cannot be stored on its own, with the reason.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self._schema_service.assert_can_change(batch, session)
            if batch.image_storing and batch.stored_alone:
                self._retry_failed_to_store(batch, session)
                session.commit()
                return batch.model
            if batch.status != BatchStatus.LOCKED:
                raise NotAllowedActionError(
                    f"Can only store a {BatchStatus.LOCKED.name} batch on its own, "
                    f"was {batch.status.name}."
                )
            project = batch.project
            if project.status not in (
                ProjectStatus.IN_PROGRESS,
                ProjectStatus.COMPLETED,
            ):
                raise NotAllowedActionError(
                    f"Can not store batch {batch.uid} on its own: project "
                    f"{project.uid} is {project.status.name}."
                )
            stored_with_project = next(
                (
                    other
                    for other in project.batches
                    if other.status
                    in (
                        BatchStatus.IMAGE_STORING,
                        BatchStatus.COMPLETED,
                    )
                    and not other.stored_alone
                ),
                None,
            )
            if stored_with_project is not None:
                raise NotAllowedActionError(
                    f"Can not store batch {batch.uid} on its own: batch "
                    f"{stored_with_project.name} is stored with the project."
                )
            self._take_over_shared_items(batch, shared_item_uids, session)
            batch.storage_folder = StorageService.batch_folder_name(
                batch.model,
                (
                    other.storage_folder
                    for other in project.batches
                    if other.storage_folder is not None and other.uid != batch.uid
                ),
            )
            batch.status = BatchStatus.IMAGE_STORING
            self._logger.info(
                f"Batch {batch.uid} set as storing on its own, into "
                f"{batch.storage_folder}."
            )
            session.commit()
            return batch.model

    def _retry_failed_to_store(self, batch: DatabaseBatch, session: Session) -> None:
        """Set the selected images of a storing batch that failed to store back
        as post-processed, as retrying each does, for storing the batch again to
        take them."""
        root = self._schema_service.root_of(batch.project, session)
        retried = 0
        for image_schema in root.images.values():
            for image in self._database_service.get_images(
                session,
                schema=image_schema,
                batch=batch.uid,
                selected=True,
                status_filter=[ImageStatus.STORING_FAILED],
            ):
                image.set_status_message("")
                image.reset_as_post_processed()
                retried += 1
        if retried > 0:
            self._logger.info(
                f"{retried} images of batch {batch.uid} that failed to store are "
                "stored again."
            )

    def _take_over_shared_items(
        self,
        batch: DatabaseBatch,
        shared_item_uids: Iterable[UUID],
        session: Session,
    ) -> None:
        """Move the shared items into the batch and lock them, see
        `set_as_storing_alone`."""
        taken_over: list[DatabaseItem] = []
        not_valid: list[str] = []
        for uid in shared_item_uids:
            item = self._database_service.get_item(session, uid)
            if item.batch_uid == batch.uid:
                continue
            if item.batch is not None and item.batch.stored_alone:
                continue
            if not item.valid:
                not_valid.append(item.identifier)
                continue
            taken_over.append(item)
        if not_valid:
            named = ", ".join(not_valid[:10])
            raise NotAllowedActionError(
                f"Can not store batch {batch.uid} on its own: it is exported with "
                f"{len(not_valid)} items of other batches that are not valid "
                f"({named}). Curate them first."
            )
        for item in taken_over:
            self._logger.info(
                f"Handing item {item.uid} of batch {item.batch_uid} over to batch "
                f"{batch.uid}, which it is exported with."
            )
            item.batch_uid = batch.uid
            self._database_service.set_item_locked(item, True)

    def set_as_exporting(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        """Start exporting the metadata of a batch stored on its own.

        Requires every selected image of it to be stored.

        Raises
        ------
        NotAllowedActionError
            If the batch is not stored on its own, or has unstored images.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self._schema_service.assert_can_change(batch, session)
            if not batch.stored_alone:
                raise NotAllowedActionError(
                    f"Can only export batch {batch.uid} on its own once it is "
                    "stored on its own."
                )
            if not batch.completed:
                raise NotAllowedActionError(
                    f"Can only export a {BatchStatus.COMPLETED.name} batch, "
                    f"was {batch.status.name}."
                )
            root = self._schema_service.root_of(batch.project, session)
            for image_schema in root.images.values():
                not_stored = self._database_service.get_item_count(
                    session, image_schema, batch=batch.uid, selected=True
                ) - self._database_service.get_item_count(
                    session,
                    image_schema,
                    batch=batch.uid,
                    selected=True,
                    status_filter=[ImageStatus.STORED],
                )
                if not_stored > 0:
                    raise NotAllowedActionError(
                        f"Cannot export batch {batch.uid}: {not_stored} selected "
                        f"{image_schema.name} image(s) are not stored."
                    )
            batch.status = BatchStatus.EXPORTING
            batch.status_message = None
            self._logger.info(f"Batch {batch.uid} set as exporting.")
            session.commit()
            return batch.model

    def set_as_exported(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        """Finish exporting a batch on its own: its bundle is complete."""
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.exporting:
                raise NotAllowedActionError(
                    f"Can only set {BatchStatus.EXPORTING.name} batch as "
                    f"{BatchStatus.EXPORTED.name}, was {batch.status.name}"
                )
            batch.status = BatchStatus.EXPORTED
            self._logger.info(f"Batch {batch.uid} set as exported.")
            self._handle_project_status(batch.project)
            session.commit()
            return batch.model

    def revert_export(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
        message: str | None = None,
    ) -> Batch:
        """Set a batch whose export failed back to completed, with a message
        for the user."""
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.exporting:
                raise NotAllowedActionError(
                    f"Can only revert {BatchStatus.EXPORTING.name} batch to "
                    f"{BatchStatus.COMPLETED.name}, was {batch.status.name}"
                )
            batch.status = BatchStatus.COMPLETED
            batch.status_message = message[:512] if message is not None else None
            self._logger.info(f"Batch {batch.uid} export reverted to completed.")
            session.commit()
            return batch.model

    def image_that_failed_to_store(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> DatabaseImage | None:
        """Return an image of the batch that failed to store, if there is one.

        A batch that has one is missing that image from the dataset in the outbox,
        and is thus not complete. The image is stored by retrying it, or excluded
        from the batch by deselecting it.

        Parameters
        ----------
        batch: UUID | Batch | DatabaseBatch
            Batch to look for an image that failed to store in.
        session: Session | None = None
            Session to use.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            return self._database_service.get_first_image_for_batch(
                session,
                batch_uid=batch.uid,
                include_status=[ImageStatus.STORING_FAILED],
                selected=True,
            )

    def storing_stopped(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> bool:
        """Whether storing the batch's images has stopped short: an image of it
        failed to store, and none is left to store.

        The batch then stays storing, though nothing stores it, until the image
        that failed is retried or deselected.

        Parameters
        ----------
        batch: UUID | Batch | DatabaseBatch
            Batch whose storing to look at.
        session: Session | None = None
            Session to use.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if self.image_that_failed_to_store(batch, session) is None:
                return False
            left_to_store = self._database_service.get_first_image_for_batch(
                session,
                batch_uid=batch.uid,
                include_status=[ImageStatus.POST_PROCESSED, ImageStatus.STORING],
                selected=True,
            )
            return left_to_store is None

    def set_as_completed(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            if not batch.image_storing:
                error = (
                    f"Can only set {BatchStatus.IMAGE_STORING.name} batch as "
                    f"{BatchStatus.COMPLETED.name}, was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            failed_image = self.image_that_failed_to_store(batch, session)
            if failed_image is not None:
                error = (
                    f"Can not set batch {batch.uid} as {BatchStatus.COMPLETED.name}, "
                    f"image {failed_image.uid} failed to store. Retry the image to "
                    f"store it, or deselect it to complete the batch without it."
                )
                raise NotAllowedActionError(error)
            batch.status = BatchStatus.COMPLETED
            self._logger.info(f"Batch {batch.uid} set as completed.")
            self._handle_project_status(batch.project)
            session.commit()
            return batch.model

    def set_as_locked(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        """Finish curating a batch: everything in it is valid and, where its
        project verifies batches, verified, and now locked.

        Nothing is written to the outbox yet — that happens when the project is
        completed, so that a batch reopened before then leaves nothing behind in
        a bundle that has been handed over.

        An item that is not valid blocks this, rather than being quietly left
        out: it is either curated until it is valid or taken out of the project
        deliberately.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self._schema_service.assert_can_change(batch, session)
            if not batch.image_post_processing_complete:
                error = (
                    f"Can only set {BatchStatus.IMAGE_POST_PROCESSING_COMPLETE.name} "
                    f"batch as {BatchStatus.LOCKED.name}, was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            validation = self._validation_service.get_validation_for_batch(batch)
            if not validation.valid:
                named = ", ".join(
                    item.identifier for item in validation.non_valid_items[:10]
                )
                error = (
                    f"Can not set batch {batch.uid} as "
                    f"{BatchStatus.LOCKED.name}: "
                    f"{len(validation.non_valid_items)} items are not valid "
                    f"({named}). Curate them, or take them out of the project."
                )
                raise NotAllowedActionError(error)
            unverified = self._verification_service.blocking(batch, session)
            if unverified:
                error = (
                    f"Can not set batch {batch.uid} as {BatchStatus.LOCKED.name}: "
                    + " ".join(unverified)
                )
                raise NotAllowedActionError(error)
            without_parent = self._samples_without_required_parent(batch, session)
            if without_parent:
                # Validated again, so that they show as not valid where they are
                # curated, and kept even though the lock is refused.
                self._validation_service.validate_relations_for(without_parent, session)
                session.commit()
                named = ", ".join(
                    self._database_service.get_item(session, uid).identifier
                    for uid in without_parent[:10]
                )
                error = (
                    f"Can not set batch {batch.uid} as {BatchStatus.LOCKED.name}: "
                    f"{len(without_parent)} samples lack a parent they require "
                    f"({named}). Curate them, or take them out of the project."
                )
                raise NotAllowedActionError(error)
            self._lock_contents(batch, True, session)
            batch.status = BatchStatus.LOCKED
            self._logger.info(f"Batch {batch.uid} set as locked.")
            self._handle_project_status(batch.project)
            session.commit()
            return batch.model

    def reopen(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        """Take a curated batch back into curation, unlocking what it holds.

        Only while the project has not been exported: after that the bundle has
        been handed over, and what is in it cannot be taken back.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self._schema_service.assert_can_change(batch, session)
            if batch.status != BatchStatus.LOCKED:
                error = (
                    f"Can only reopen a {BatchStatus.LOCKED.name} batch, "
                    f"was {batch.status.name}"
                )
                raise NotAllowedActionError(error)
            if batch.project.status not in (
                ProjectStatus.IN_PROGRESS,
                ProjectStatus.COMPLETED,
            ):
                error = (
                    f"Can not reopen batch {batch.uid}: project "
                    f"{batch.project.uid} is {batch.project.status.name}."
                )
                raise NotAllowedActionError(error)
            self._lock_contents(batch, False, session)
            batch.status = BatchStatus.IMAGE_POST_PROCESSING_COMPLETE
            self._logger.info(f"Batch {batch.uid} reopened for curation.")
            self._handle_project_status(batch.project)
            session.commit()
            return batch.model

    def assert_no_conflicts(self, batch: DatabaseBatch, session: Session) -> None:
        """Refuse to start processing images for a batch whose items depend on
        items deleted in other batches.

        Only checked while the batch is searched and not yet processing
        images, which is when the conflicts can be decided, on the Search page.
        Once processing starts, what is deleted is frozen and the conflicts can
        no longer be decided.

        Parameters
        ----------
        batch: DatabaseBatch
            Batch about to start processing images.
        session: Session
            Session to look in.

        Raises
        ------
        NotAllowedActionError
            If items of the batch depend on items deleted in other batches.
        """
        if batch.status != BatchStatus.METADATA_SEARCH_COMPLETE:
            return
        deleted = self._database_service.get_deleted_items_depended_on(
            session,
            batch,
            self._schema_service.root_of(batch.project, session).items.values(),
        )
        if deleted:
            raise NotAllowedActionError(
                f"Cannot start processing images for batch {batch.name}: its items "
                f"depend on {len(deleted)} items deleted in other batches. Restore "
                "or delete the search results in conflict on the Search page first."
            )

    def freeze_removed(self, batch: DatabaseBatch, session: Session) -> int:
        """Freeze every item taken out of the batch: mark it frozen and lock
        it, so that it can no longer be put back. Nothing is committed.

        Done as the batch starts processing images. An image put back after
        that would be one that was never processed, so what is out of the
        project then stays out. It is kept, with what a curator noted on it,
        and stays editable only where a locked item is.

        Parameters
        ----------
        batch: DatabaseBatch
            Batch whose items taken out of the project are frozen.
        session: Session
            Session to use. The caller commits.

        Returns
        -------
        int
            How many items were frozen.
        """
        root = self._schema_service.root_of(batch.project, session)
        frozen = 0
        for schema in root.items.values():
            for item in self._database_service.get_items(
                session=session, schema=schema, batch=batch, selected=False
            ):
                if item.frozen:
                    continue
                self._database_service.freeze_item(item)
                frozen += 1
        if frozen:
            self._logger.info(f"Froze {frozen} item(s) taken out of batch {batch.uid}.")
        return frozen

    def _lock_contents(
        self, batch: DatabaseBatch, locked: bool, session: Session
    ) -> None:
        """Lock or unlock everything the batch holds, attributes included.

        Unlocking leaves frozen items locked: they were out of the project
        when the batch started processing images, see
        :py:meth:`freeze_removed`, and a batch reopened is still past that.
        What was taken out after that is unlocked with the rest. Nothing is
        committed.

        Parameters
        ----------
        batch: DatabaseBatch
            Batch whose items and attributes are locked or unlocked.
        locked: bool
            True to lock, False to unlock.
        session: Session
            Session to use. The caller commits.
        """
        root = self._schema_service.root_of(batch.project, session)
        items = (
            item
            for schema in root.items.values()
            for item in self._database_service.get_items(
                session=session, schema=schema, batch=batch
            )
        )
        for item in items:
            if not locked and item.frozen:
                continue
            self._database_service.set_item_locked(item, locked)

    def set_as_deleting(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
    ) -> Batch:
        """Mark the batch for deletion, ahead of the task that deletes it.

        Not while a worker holds it: what a search or an image task writes to a
        batch being deleted is written to nothing. Not once it is curated
        either. A locked batch is reopened first, so that taking it out of the
        project is done deliberately, and a batch whose images are in, or on
        their way to, the outbox is part of what has been handed over.

        Not the default batch, which is where what other batches hang off is
        handed to, and not a batch of a project that is itself being deleted,
        which takes the batch with it.

        A batch already marked, or left deleted or failed by a delete that did
        not finish, can be marked again: that is how such a delete is rerun.
        """
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            self._schema_service.assert_can_change(batch, session)
            if batch.project.default_batch_uid == batch.uid:
                raise NotAllowedActionError("The default batch cannot be deleted.")
            if batch.project.deleting:
                raise NotAllowedActionError(
                    f"Cannot delete batch {batch.uid}: its project is being deleted."
                )
            status = batch.status.name
            if batch.status in RUNNING_BATCH_STATUSES:
                raise NotAllowedActionError(
                    f"Cannot delete batch {batch.uid} while it is {status}; "
                    "wait for the current operation to finish."
                )
            if batch.status == BatchStatus.LOCKED:
                raise NotAllowedActionError(
                    f"Cannot delete batch {batch.uid} while it is {status}; "
                    "reopen it first."
                )
            if batch.status in (
                BatchStatus.COMPLETED,
                BatchStatus.EXPORTING,
                BatchStatus.EXPORTED,
            ):
                raise NotAllowedActionError(
                    f"Cannot delete batch {batch.uid} while it is {status}; "
                    "its images are in the outbox."
                )
            batch.status = BatchStatus.DELETING
            batch.status_message = None
            self._logger.info(f"Batch {batch.uid} set as deleting.")
            session.commit()
            return batch.model

    def set_as_failed(
        self,
        batch: UUID | Batch | DatabaseBatch,
        session: Session | None = None,
        message: str | None = None,
    ) -> Batch:
        """Set batch as failed, with an optional message for the user."""
        with self._database_service.get_session(session) as session:
            batch = self._database_service.get_batch(session, batch)
            batch.status = BatchStatus.FAILED
            batch.status_message = message[:512] if message is not None else None
            self._logger.info(f"Batch {batch.uid} set as failed: {message}")
            session.commit()
            return batch.model

    def _samples_without_required_parent(
        self, batch: DatabaseBatch, session: Session
    ) -> list[UUID]:
        """The selected samples of the batch that lack a parent their schema
        requires, such as a slide with no block.

        Read from the links rather than from what validation stored, which a
        link going without the sample being validated again leaves saying the
        sample is valid. What the lock lets through is exported, and a slide on
        no block is exported under no specimen, case or patient.
        """
        root = self._schema_service.root_of(batch.project, session)
        return [
            uid
            for sample_schema in root.samples.values()
            for relation in sample_schema.parents
            if relation.parents.required
            for uid in self._database_service.selected_samples_without_parent(
                session, batch.uid, sample_schema.uid, relation.parent_uid
            )
        ]

    def _handle_project_status(self, project: DatabaseProject):
        # A project on its way out is not brought back by what happens to its
        # batches: a batch of it deleted first would otherwise leave the rest
        # curated, and the project completed instead of deleting.
        if project.deleting:
            return
        batches = project.batches
        # Curated counts as done for the project: the images are written when
        # the project is completed, so waiting for them here would be waiting
        # for something this decides to start.
        any_all_completed_batch_in_project = all(
            batch.status
            in (
                BatchStatus.LOCKED,
                BatchStatus.COMPLETED,
                BatchStatus.EXPORTING,
                BatchStatus.EXPORTED,
            )
            for batch in batches
        )
        # Nested rather than chained: written as `if done and not completed /
        # elif completed`, a project that is done and already completed falls to
        # the second branch and is put back in progress by the very call that
        # finished it.
        if any_all_completed_batch_in_project:
            if project.status != ProjectStatus.COMPLETED:
                project.status = ProjectStatus.COMPLETED
        elif project.status == ProjectStatus.COMPLETED:
            project.status = ProjectStatus.IN_PROGRESS
