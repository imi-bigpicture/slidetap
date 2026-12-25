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
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from uuid import UUID

from slidetap.application_policy import ApplicationPolicy
from slidetap.model import (
    Batch,
    BatchStatus,
    Image,
    ImageSchema,
    ImageStatus,
    NotAllowedActionError,
    NotFoundError,
    Project,
    ProjectNotCompletedError,
)
from slidetap.services import BatchService, DatabaseService, SchemaService
from slidetap.task import DeferError, Scheduler


class ImagePipelineService:
    """Orchestrates the image processing pipeline.

    Owns the lifecycle that flows through `image.status`: download,
    pre-process, post-process, store, and retry. Combines what used to be
    separate import and export services — the split was conceptual, not
    structural, and they shared every dependency.
    """

    def __init__(
        self,
        scheduler: Scheduler,
        batch_service: BatchService,
        schema_service: SchemaService,
        database_service: DatabaseService,
        application_policy: ApplicationPolicy,
    ):
        self._application_policy = application_policy
        self._scheduler = scheduler
        self._batch_service = batch_service
        self._schema_service = schema_service
        self._database_service = database_service
        self._logger = logging.getLogger(__name__)

    def assert_can_retry(self, image_uids: Iterable[UUID]) -> None:
        """Refuse retrying images unless every one of them can be retried.

        Checked for all the images before any is retried, so that a refusal
        leaves every image as it was rather than some of them queued.

        Raises
        ------
        NotFoundError
            If an image does not exist.
        NotAllowedActionError
            If the project of an image cannot be changed.
        """
        with self._database_service.get_session() as session:
            for image_uid in image_uids:
                image = self._database_service.get_optional_image(session, image_uid)
                if image is None:
                    raise NotFoundError(f"Image {image_uid} does not exist.")
                self._schema_service.assert_can_change(image, session)

    def retry(self, image_uid: UUID) -> None:
        """Retry processing for a single failed image.

        Only acts on terminal-failure statuses (``*_FAILED``). Images in
        an in-progress state (``DOWNLOADING`` / ``PRE_PROCESSING`` /
        ``POST_PROCESSING`` / ``STORING``) are left alone, as Procrastinate's
        stalled-job recovery handles those (see
        :func:`slidetap.task.tasks.retry_stalled_jobs`).

        An image that failed to store is stored by storing its batch again, as
        storing is done for a batch at a time. The batch is still storing, as it
        is not completed while an image it stores has failed to store.

        A retry that cannot be queued sets the image back to the status it
        failed with, with why, so that it can be retried again.

        Where images are not pre-processed separately, an image that failed to
        download or pre-process in a batch not yet post-processing is only set
        back: post-processing the batch takes it on, so that it is not
        converted before the batch is curated for it.
        """
        retry_action: Callable[[], None]

        with self._database_service.get_session() as session:
            image = self._database_service.get_image(session, image_uid)
            if image is None:
                raise ValueError(f"Image {image_uid} does not exist.")
            # Storing is exporting the image, and the rest is processing it.
            self._schema_service.assert_can_change(image, session)
            failed_status = image.status
            pre_process = self._pre_process_retry(image.batch.status)

            if image.status == ImageStatus.DOWNLOADING_FAILED:
                image.set_status_message("")
                image.reset_as_not_started()
                retry_action = partial(pre_process, image.model)
            elif image.status == ImageStatus.PRE_PROCESSING_FAILED:
                image.set_status_message("")
                image.reset_as_downloaded()
                retry_action = partial(pre_process, image.model)
            elif image.status == ImageStatus.POST_PROCESSING_FAILED:
                image.set_status_message("")
                image.reset_as_pre_processed()
                retry_action = partial(self._scheduler.post_process_image, image.model)
            elif image.status == ImageStatus.STORING_FAILED:
                image.set_status_message("")
                image.reset_as_post_processed()
                retry_action = partial(
                    self._scheduler.store_images_in_batch, image.batch.model
                )
            else:
                return

        try:
            retry_action()
        except Exception as exception:
            self._logger.error(
                f"Failed to queue retry of image {image_uid}", exc_info=True
            )
            self._fail_images({image_uid: exception}, failed_status)

    def pre_process_batch(self, batch_uid: UUID) -> Batch | None:
        """Pre-process a batch.

        Refused while items of the batch depend on items deleted in other
        batches, see :py:meth:`BatchService.assert_no_conflicts`. What is out
        of the project is locked first, so that it stays out, see
        :py:meth:`BatchService.freeze_removed`. An image whose task cannot be
        queued is set as failed to download, to be retried as any image that
        failed is. The batch is finished once no image is on its way, which for
        a batch without images is at once.
        """
        with self._database_service.get_session() as session:
            database_batch = self._database_service.get_optional_batch(
                session, batch_uid
            )
            if database_batch is None:
                return None
            self._schema_service.assert_can_change(database_batch, session)
            root = self._schema_service.root_of(database_batch.project, session)
            self._batch_service.assert_no_conflicts(database_batch, session)
            self._batch_service.freeze_removed(database_batch, session)
            batch = self._batch_service.set_as_pre_processing(database_batch, session)
            session.commit()
        for image_schema in root.images.values():
            self._logger.info(
                f"Pre-processing images for batch {batch.uid} "
                f"and schema {image_schema.uid}."
            )
            image_uids = self._image_uids_in_batch(batch.uid, image_schema)
            if image_uids:
                try:
                    self._scheduler.pre_process_images(image_uids)
                except DeferError as error:
                    self._fail_images(error.failures, ImageStatus.DOWNLOADING_FAILED)
        self._batch_service.finish_pre_processing_if_settled(batch.uid)
        return self._batch_service.get(batch.uid)

    def export(self, batch_uid: UUID) -> Batch | None:
        """Post-process a batch (export).

        Refused, as pre-processing is, while items of the batch depend on items
        deleted in other batches. What was taken out of the project since
        pre-processing is locked first, as pre-processing does. An image whose
        task cannot be queued is set as failed to post-process, to be retried
        as any image that failed is. The batch is finished once no image is on
        its way, which for a batch without images is at once.
        """
        with self._database_service.get_session() as session:
            database_batch = self._database_service.get_batch(session, batch_uid)
            self._schema_service.assert_can_change(database_batch, session)
            root = self._schema_service.root_of(database_batch.project, session)
            self._batch_service.assert_no_conflicts(database_batch, session)
            self._batch_service.freeze_removed(database_batch, session)
            batch = self._batch_service.set_as_post_processing(
                database_batch, False, session
            )
        for image_schema in root.images.values():
            self._logger.info(
                f"Post processing images of schema {image_schema.name} "
                f"for batch {batch.uid}."
            )
            image_uids = self._image_uids_in_batch(batch.uid, image_schema)
            if image_uids:
                try:
                    self._scheduler.post_process_images(image_uids)
                except DeferError as error:
                    self._fail_images(error.failures, self._post_processing_failure)
        self._batch_service.finish_post_processing_if_settled(batch.uid)
        return self._batch_service.get(batch.uid)

    def complete_project(self, project_uid: UUID) -> Project:
        """Write the images of every curated batch of a completed project to the
        outbox, as :meth:`store_project` does.

        Raises
        ------
        NotFoundError
            If there is no project with the uid.
        ProjectNotCompletedError
            If a batch of the project is not curated.
        """
        with self._database_service.get_session() as session:
            project = self._database_service.get_optional_project(session, project_uid)
            if project is None:
                raise NotFoundError(f"Project {project_uid} not found.")
            if not project.completed:
                raise ProjectNotCompletedError(project_uid)
            completed = project.model
        self._logger.info(f"Storing images of project {project_uid} to outbox.")
        self.store_project(project_uid)
        return completed

    def store_project(self, project_uid: UUID) -> None:
        """Write every curated batch of a project to the outbox.

        Storing waits for the project rather than following each batch, so that
        a batch reopened until then leaves nothing behind in a bundle that has
        been handed over. A batch already storing is stored again, which is how
        an attempt that failed part-way is resumed.

        Every batch is tried. A batch whose storing cannot be queued is left
        storing, to be stored by completing the project again, and raises once
        the other batches are queued.

        Refused where a batch of the project is stored on its own, as the
        project bundle would name items whose images are in that batch's bundle.
        """
        with self._database_service.get_session() as session:
            self._schema_service.assert_can_change(
                self._database_service.get_project(session, project_uid), session
            )
        batches = list(self._batch_service.get_all(project_uid=project_uid))
        alone = next((batch for batch in batches if batch.stored_alone), None)
        if alone is not None:
            raise NotAllowedActionError(
                f"Batch {alone.name} is stored on its own, so the project is not "
                "stored as a whole. Store and export each batch on its own."
            )
        failures: dict[UUID, Exception] = {}
        for batch in batches:
            if batch.status in (
                BatchStatus.LOCKED,
                BatchStatus.IMAGE_STORING,
            ):
                stored = self._batch_service.set_as_storing(batch.uid)
                try:
                    self._scheduler.store_images_in_batch(stored)
                except Exception as exception:
                    self._logger.error(
                        f"Failed to queue storing of batch {batch.uid}", exc_info=True
                    )
                    failures[batch.uid] = exception
        if failures:
            batch_uid, exception = next(iter(failures.items()))
            raise RuntimeError(
                f"Failed to queue storing of {len(failures)} batch(es), "
                f"batch {batch_uid}: {exception}"
            ) from exception

    def _pre_process_retry(self, batch_status: BatchStatus) -> Callable[[Image], None]:
        """What takes on an image set back for its download or pre-processing
        to be retried, as its batch is.

        Post-processing it where its batch is post-processing, which
        pre-processes it first. Otherwise pre-processing it, where images are
        pre-processed separately, and else nothing: post-processing the batch
        takes it on.
        """
        if batch_status in (
            BatchStatus.IMAGE_POST_PROCESSING,
            BatchStatus.IMAGE_POST_PROCESSING_COMPLETE,
        ):
            return self._scheduler.post_process_image
        if self._application_policy.pre_processes_images_separately:
            return self._scheduler.download_and_pre_process_image
        return lambda image: None

    @staticmethod
    def _post_processing_failure(status: ImageStatus) -> ImageStatus:
        """How an image whose post-processing could not be queued fails, by
        the step it is at. One not pre-processed, as where images are not
        pre-processed separately, fails at the step it would have started
        with, so that a retry goes on from there."""
        if status == ImageStatus.NOT_STARTED:
            return ImageStatus.DOWNLOADING_FAILED
        if status == ImageStatus.DOWNLOADED:
            return ImageStatus.PRE_PROCESSING_FAILED
        return ImageStatus.POST_PROCESSING_FAILED

    def _fail_images(
        self,
        failures: Mapping[UUID, BaseException],
        status: ImageStatus | Callable[[ImageStatus], ImageStatus],
    ) -> None:
        """Set images whose task could not be queued as failed, with why: as
        the status given, or as the status given for the one it is at.

        Set as failed rather than left waiting for a task that does not exist,
        so that the batch can settle around them and they can be retried.
        """
        with self._database_service.get_session() as session:
            for image_uid, exception in failures.items():
                image = self._database_service.get_optional_image(session, image_uid)
                if image is None:
                    continue
                image.status = (
                    status
                    if isinstance(status, ImageStatus)
                    else (status(image.status))
                )
                image.set_status_message(f"Failed to queue processing: {exception}")

    def _image_uids_in_batch(
        self, batch_uid: UUID, image_schema: ImageSchema
    ) -> list[UUID]:
        with self._database_service.get_session(commit=False) as session:
            # What is out of the project is kept, locked, and not processed.
            images = self._database_service.get_images(
                session, schema=image_schema, batch=batch_uid, selected=True
            )
            return [image.uid for image in images]
