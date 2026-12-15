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

"""Background task definitions.

Each ``@dishka_task`` declaration registers a Procrastinate task and
its Dishka-resolved dependencies. Tasks are routed across four queues
(``image_processing``, ``image_storing``, ``metadata_import``,
``default``), each with workers of its own, so that each can be sized
and paused on its own. A per-task ``priority`` controls dispatch order
within a queue when slots free.

Image tasks (``download_and_pre_process_image``, ``post_process_image``)
are idempotent under redelivery: an entry guard inspects the image's
status to decide whether to run both phases, only pre-process, take
over from a dead worker, or skip. ``inject_task_id=True`` makes the
current job id available as a ``task_id`` parameter for the entry guard
to record on the image row.

Tasks that are retried on a :class:`TransientTaskError` take a
``will_retry`` parameter (``inject_will_retry=True``). A transient failure
that will be retried leaves what the task works on for the retry to claim,
and one on the last attempt is handled as any other failure, so that the
image, batch or project is left failed rather than waiting for a retry that
is not coming.

The image phases hold no database session while they download, read or
convert an image: what is needed is read in one session, the work is done,
and what came of it is written in another.
"""

import logging
from collections.abc import Callable
from enum import IntEnum, StrEnum
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from dishka import FromDishka
from procrastinate import App as TaskApp
from procrastinate import Blueprint, RetryStrategy
from procrastinate.jobs import Job as TaskJob
from sqlalchemy.orm import Session

from slidetap.application_policy import ApplicationPolicy
from slidetap.config import TaskConfig
from slidetap.database import (
    DatabaseImage,
    DatabaseImageFile,
    DatabaseMetadataSearchItem,
)
from slidetap.external_interfaces import (
    ImageExportInterface,
    ImageImportInterface,
    MetadataExportInterface,
    MetadataImportInterface,
    TransientTaskError,
)
from slidetap.image_processor.dicom_metadata import DicomMetadataWriter
from slidetap.model import (
    Batch,
    Dataset,
    Image,
    ImageFile,
    ImageStatus,
    NotAllowedActionError,
    Project,
)
from slidetap.services import (
    AttributeService,
    BatchService,
    DatabaseService,
    ItemService,
    MapperService,
    MetadataSearchItemService,
    MigrationService,
    ProjectService,
    ReviewService,
    SchemaService,
    StorageService,
)
from slidetap.task.dishka_integration import dishka_task

logger = logging.getLogger(__name__)


slidetap_tasks = Blueprint()
"""Procrastinate blueprint that every task in this module registers against.

The :class:`App` constructed via :class:`TaskAppProvider` attaches this
blueprint at construction time.
"""


class TaskQueue(StrEnum):
    """Routing labels for task definitions."""

    IMAGE = "image_processing"
    """Downloading and processing images."""

    STORING = "image_storing"
    """Storing processed images to the outbox."""

    METADATA = "metadata_import"
    DEFAULT = "default"


class TaskPriority(IntEnum):
    """Dispatch priority — higher value picked first when a slot frees."""

    LOW = -10
    """Long-running work — image processing, bulk metadata import."""

    NORMAL = 0
    """Default-importance work."""

    HIGH = 10
    """Quick, latency-sensitive tasks — retries, remaps."""


_TRANSIENT_RETRY = RetryStrategy(
    max_attempts=3,
    exponential_wait=3,
    retry_exceptions=[TransientTaskError],
)
"""Retry policy for tasks that may hit transient failures.

Implementations of the external interfaces signal "retry me" by raising
:class:`TransientTaskError`. Any other exception, and a transient one on the
last attempt, is terminal and ends the task in its failure path (status
FAILED, FAILED batch, etc.). Waits scale exponentially: 3 s, 9 s, 27 s.
"""


def _not_retried(exception: BaseException) -> bool:
    """The ``will_retry`` of a task run outside a worker, which is not retried."""
    return False


def _reset_image(
    database_service: DatabaseService,
    image_uid: UUID,
    reset: Callable[[DatabaseImage], None],
) -> None:
    """Set the image back to the status the retry of the task claims it from.

    A reset that fails is logged rather than raised, so that what is raised
    from the task is the failure that has it retried.
    """
    try:
        with database_service.get_session() as session:
            database_image = database_service.get_optional_image(session, image_uid)
            if database_image is not None:
                reset(database_image)
    except Exception:
        logger.error(
            f"Failed to set image {image_uid} back for a retry.", exc_info=True
        )


def _fail_image(
    database_service: DatabaseService,
    image_uid: UUID,
    exception: BaseException,
    failed_setter: Callable[[DatabaseImage], None],
    fallback_status: ImageStatus,
    on_failed: Callable[[Session], object] | None = None,
) -> None:
    """Set the image as failed with what went wrong, in a session of its own.

    An image that is no longer in the database has nothing to record the
    failure on, and is left as it is.
    """
    with database_service.get_session() as session:
        database_image = database_service.get_optional_image(session, image_uid)
        if database_image is None:
            logger.warning(
                f"Image {image_uid} no longer exists, its failure is not recorded: "
                f"{exception}"
            )
            return
        _record_image_phase_failure(
            database_image,
            exception,
            partial(failed_setter, database_image),
            fallback_status,
        )
        if on_failed is not None:
            on_failed(session)


def _record_image_phase_failure(
    database_image: DatabaseImage,
    exception: BaseException,
    failed_setter: Callable[[], None],
    fallback_status: ImageStatus,
) -> None:
    try:
        database_image.set_status_message(str(exception))
        failed_setter()
    except Exception:
        logger.error(
            f"Also failed to set failure status for {database_image.uid}, "
            f"force-setting",
            exc_info=True,
        )
        database_image.status = fallback_status
        database_image.set_status_message(str(exception))


@dishka_task(
    slidetap_tasks,
    name="download_and_pre_process_image",
    queue=TaskQueue.IMAGE,
    priority=TaskPriority.LOW,
    inject_task_id=True,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def download_and_pre_process_image(
    image_uid: UUID | str,
    task_id: str,
    image_import_interface: FromDishka[ImageImportInterface],
    metadata_import_interface: FromDishka[MetadataImportInterface],
    application_policy: FromDishka[ApplicationPolicy],
    database_service: FromDishka[DatabaseService],
    review_service: FromDishka[ReviewService],
    batch_service: FromDishka[BatchService],
    attribute_service: FromDishka[AttributeService],
    schema_service: FromDishka[SchemaService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Download then pre-process the image with given UID.

    Idempotent under redelivery. The entry guard checks status and bails
    on work already in progress; jobs left in-progress by a dead worker
    are recovered by the periodic :func:`retry_stalled_jobs` task, which
    resets status before re-queueing.

    Not started for a project on a root the application cannot process images
    on, as a task queued before a deploy can be, nor for an image that no
    longer exists, nor where the application does not pre-process images
    separately, as one queued before it stopped doing so can be.
    """
    if isinstance(image_uid, str):
        image_uid = UUID(image_uid)
    logger.info(f"Download and pre-process image {image_uid}")
    if not application_policy.pre_processes_images_separately:
        logger.warning(
            f"Image {image_uid} is not pre-processed: the application does not "
            "pre-process images separately."
        )
        return
    with database_service.get_session() as session:
        database_image = database_service.get_optional_image(session, image_uid)
        if database_image is None:
            logger.warning(f"Image {image_uid} does not exist, not processing it.")
            return
        refusal = schema_service.change_refusal(database_image)
        if refusal is not None:
            logger.warning(f"Image {image_uid} is not processed: {refusal}.")
            batch_service.set_as_failed(
                database_image.batch,
                session,
                message=f"The project cannot be changed: {refusal}.",
            )
            return

    with database_service.get_session() as session:
        database_image = database_service.get_image_for_update(session, image_uid)
        batch_uid = database_image.batch_uid

        if (
            database_image.pre_processed
            or database_image.post_processing
            or database_image.post_processing_failed
            or database_image.processed
            or database_image.storing_failed
        ):
            logger.info(
                f"Image {image_uid} already past pre-processing "
                f"(status={database_image.status.name}), skipping"
            )
            return

        if database_image.downloading or database_image.pre_processing:
            logger.info(
                f"Image {image_uid} already in progress "
                f"(status={database_image.status.name}), skipping"
            )
            return

        if database_image.not_started:
            database_image.set_as_downloading()
            session.commit()
            needs_download = True
        elif database_image.downloaded:
            database_image.set_as_pre_processing()
            session.commit()
            needs_download = False
        else:
            logger.info(
                f"Image {image_uid} in non-resumable state "
                f"(status={database_image.status.name}), skipping"
            )
            return

    _download_and_import(
        image_uid,
        task_id,
        needs_download,
        image_import_interface,
        metadata_import_interface,
        database_service,
        review_service,
        attribute_service,
        will_retry,
    )
    # Whether it was pre-processed or failed to be, the image is settled.
    batch_service.finish_pre_processing_if_settled(batch_uid)


def _download_and_import(
    image_uid: UUID,
    task_id: str,
    needs_download: bool,
    image_import_interface: ImageImportInterface,
    metadata_import_interface: MetadataImportInterface,
    database_service: DatabaseService,
    review_service: ReviewService,
    attribute_service: AttributeService,
    will_retry: Callable[[BaseException], bool],
) -> bool:
    """Pre-process an image claimed for it: download it, where needs_download,
    as it is then claimed for downloading, then import its metadata from its
    files.

    True where it is pre-processed. False where it failed to be, which settles
    it, or was left where it could not go on from.
    """
    if needs_download:
        downloaded = _run_download_phase(
            image_uid,
            image_import_interface,
            database_service,
            review_service,
            will_retry,
        )
        if not downloaded:
            return False

        with database_service.get_session() as session:
            database_image = database_service.get_image_for_update(session, image_uid)
            if not database_image.downloaded:
                logger.warning(
                    f"Image {image_uid} not in DOWNLOADED after download "
                    f"(status={database_image.status.name}), skipping pre-process"
                )
                return False
            database_image.set_as_pre_processing()
            session.commit()

    return _run_pre_process_phase(
        image_uid,
        task_id,
        metadata_import_interface,
        database_service,
        attribute_service,
        will_retry,
    )


def _run_download_phase(
    image_uid: UUID,
    image_import_interface: ImageImportInterface,
    database_service: DatabaseService,
    review_service: ReviewService,
    will_retry: Callable[[BaseException], bool],
) -> bool:
    """Download the image, holding no database session while it downloads.

    A failure that has the task retried sets the image back as not started for
    the retry to claim, and is raised. Any other failure, including writing
    what was downloaded, sets the image as failed to download.
    """
    with database_service.get_session() as session:
        database_image = database_service.get_image(session, image_uid)
        image = database_image.model
        project = database_image.batch.project.model
    try:
        image_folder, image_files = image_import_interface.download(image, project)
        with database_service.get_session() as session:
            database_image = database_service.get_image_for_update(session, image_uid)
            database_image.files.clear()
            database_image.folder_path = str(image_folder)
            for image_file in image_files:
                database_image_file = DatabaseImageFile(database_image, image_file.name)
                session.add(database_image_file)
                database_image.files.add(database_image_file)
            database_image.set_as_downloaded()
        return True
    except Exception as exception:
        if will_retry(exception):
            _reset_image(
                database_service, image_uid, DatabaseImage.reset_as_not_started
            )
            raise
        logger.error(f"Failed to download image {image_uid}", exc_info=True)
        # Raised rather than taken out of the project: an image the source
        # would not hand over is a fact about the case, and which of the two
        # ways of dealing with it applies, fetch it again or leave it out, is a
        # decision, not something to make on a curator's behalf while nobody is
        # looking. Being failed makes it invalid, so what is raised here is
        # settled by the same thing that settles anything else: the image
        # becoming valid, or leaving the project.
        _fail_image(
            database_service,
            image_uid,
            exception,
            DatabaseImage.set_as_downloading_failed,
            ImageStatus.DOWNLOADING_FAILED,
            on_failed=lambda session: review_service.item_became_invalid(
                image_uid, session=session
            ),
        )
        return False


def _run_pre_process_phase(
    image_uid: UUID,
    task_id: str,
    metadata_import_interface: MetadataImportInterface,
    database_service: DatabaseService,
    attribute_service: AttributeService,
    will_retry: Callable[[BaseException], bool],
) -> bool:
    """Read the image's files, holding no database session while it reads.

    A failure that has the task retried sets the image back as downloaded for
    the retry to claim, and is raised. Any other failure, including writing
    what was read, sets the image as failed to pre-process.
    """
    with database_service.get_session() as session:
        database_image = database_service.get_image(session, image_uid)
        image = database_image.model
        batch = database_image.batch.model
        project = database_image.batch.project.model
    try:
        pre_processed = metadata_import_interface.import_image_metadata(
            image, batch, project, task_id
        )
        with database_service.get_session() as session:
            database_image = database_service.get_image_for_update(session, image_uid)
            _save_pre_processed(
                database_image, pre_processed, attribute_service, session
            )
            database_image.set_as_pre_processed()
        return True
    except Exception as exception:
        if will_retry(exception):
            _reset_image(database_service, image_uid, DatabaseImage.reset_as_downloaded)
            raise
        logger.error(f"Failed to pre-process image {image_uid}", exc_info=True)
        _fail_image(
            database_service,
            image_uid,
            exception,
            DatabaseImage.set_as_pre_processing_failed,
            ImageStatus.PRE_PROCESSING_FAILED,
        )
        return False


def _save_pre_processed(
    database_image: DatabaseImage,
    pre_processed: Image,
    attribute_service: AttributeService,
    session: Session,
) -> None:
    """Put what pre-processing the image gave on it: its files, and what they
    say."""
    database_image.folder_path = str(pre_processed.folder_path)
    database_image.files.clear()
    for image_file in pre_processed.files:
        new_file = DatabaseImageFile(database_image, image_file.filename)
        session.add(new_file)
        database_image.files.add(new_file)
    _save_what_the_files_say(database_image, pre_processed, attribute_service, session)


def _save_what_the_files_say(
    database_image: DatabaseImage,
    read: Image,
    attribute_service: AttributeService,
    session: Session,
) -> None:
    """Put what reading the image files gave on the image: the attributes and
    the metadata they say."""
    attribute_service.update_for_item(database_image, read.attributes.values(), session)
    # What the file said about itself, kept from the reading of it that put
    # these attributes in the item, to write over when the metadata is written
    # into DICOM.
    database_image.source_metadata = read.source_metadata


@dishka_task(
    slidetap_tasks,
    name="post_process_image",
    queue=TaskQueue.IMAGE,
    priority=TaskPriority.LOW,
    inject_task_id=True,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def post_process_image(
    image_uid: UUID | str,
    task_id: str,
    image_export_interface: FromDishka[ImageExportInterface],
    image_import_interface: FromDishka[ImageImportInterface],
    database_service: FromDishka[DatabaseService],
    batch_service: FromDishka[BatchService],
    storage_service: FromDishka[StorageService],
    schema_service: FromDishka[SchemaService],
    review_service: FromDishka[ReviewService],
    attribute_service: FromDishka[AttributeService],
    application_policy: FromDishka[ApplicationPolicy],
    metadata_import_interface: FromDishka[MetadataImportInterface],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Post-process (export) the image with given UID.

    No database session is held while the image is downloaded or converted. A
    failure that has the task retried removes what the attempt wrote, sets the
    image back for the retry to claim, and is raised. Any other failure,
    including writing what came of the conversion, removes what was written and
    sets the image as failed to post-process, which settles it for the batch.

    An image not pre-processed, as where images are not pre-processed
    separately, is pre-processed first, in this task: downloaded if it is not,
    and its metadata imported from its files. A failure there settles it as
    failed to download or pre-process, and a retry goes on from where it
    failed. A converted image's download is removed where images are not
    pre-processed separately, as nothing views it. One that failed to be
    converted keeps it, for a retry to convert from.
    """
    if isinstance(image_uid, str):
        image_uid = UUID(image_uid)
    logger.info(f"Post processing image {image_uid}")
    with database_service.get_session() as session:
        database_image = database_service.get_optional_image(session, image_uid)
        if database_image is None:
            logger.warning(f"Image {image_uid} does not exist, not processing it.")
            return
        refusal = schema_service.change_refusal(database_image)
        if refusal is not None:
            logger.warning(f"Image {image_uid} is not processed: {refusal}.")
            batch_service.set_as_failed(
                database_image.batch,
                session,
                message=f"The project cannot be changed: {refusal}.",
            )
            return

    with database_service.get_session() as session:
        database_image = database_service.get_image_for_update(session, image_uid)
        batch_uid = database_image.batch_uid
        # One not pre-processed, as where images are not pre-processed before
        # curation, is pre-processed first.
        needs_download = database_image.not_started
        pre_processes = needs_download or database_image.downloaded
        if needs_download:
            database_image.set_as_downloading()
        elif database_image.downloaded:
            database_image.set_as_pre_processing()
        elif database_image.pre_processed:
            database_image.set_as_post_processing()
        else:
            logger.info(
                f"Image {image_uid} not in a state to post-process "
                f"(status={database_image.status.name}), skipping"
            )
            session.commit()
            return
        session.commit()

    if pre_processes:
        if not _download_and_import(
            image_uid,
            task_id,
            needs_download,
            image_import_interface,
            metadata_import_interface,
            database_service,
            review_service,
            attribute_service,
            will_retry,
        ):
            # An image that failed is settled too, and can be the last one the
            # batch was waiting for.
            batch_service.finish_post_processing_if_settled(batch_uid)
            return
        with database_service.get_session() as session:
            database_image = database_service.get_image_for_update(session, image_uid)
            database_image.set_as_post_processing()

    with database_service.get_session() as session:
        database_image = database_service.get_image(session, image_uid)
        image = database_image.model
        batch = database_image.batch.model
        project = database_image.batch.project.model

    try:
        post_processed = image_export_interface.export(
            image, batch, project, task_id=task_id
        )
        with database_service.get_session() as session:
            database_image = database_service.get_image_for_update(session, image_uid)
            database_image.folder_path = str(post_processed.folder_path)
            database_image.thumbnail_path = (
                str(post_processed.thumbnail_path)
                if post_processed.thumbnail_path
                else None
            )
            database_image.files.clear()
            for image_file in post_processed.files:
                # With the checksum taken as it was copied to processing, kept
                # as long as the file is moved as it is.
                new_file = DatabaseImageFile(
                    database_image, image_file.filename, image_file.checksum
                )
                session.add(new_file)
                database_image.files.add(new_file)
            database_image.format = post_processed.format
            # What the files now say, so that storing them can tell whether it
            # has to say it again. From the processing that wrote them; empty
            # where it wrote no metadata of its own.
            database_image.metadata_digest = post_processed.metadata_digest
            database_image.set_as_post_processed()
    except Exception as exception:
        storage_service.cleanup_processing_task(project, task_id)
        if will_retry(exception):
            _reset_image(
                database_service, image_uid, DatabaseImage.reset_as_pre_processed
            )
            raise
        logger.error(f"Failed to post-process image {image_uid}", exc_info=True)
        _fail_image(
            database_service,
            image_uid,
            exception,
            DatabaseImage.set_as_post_processing_failed,
            ImageStatus.POST_PROCESSING_FAILED,
        )
    else:
        if not application_policy.pre_processes_images_separately:
            # Converted and on record, and not viewed from its download: the
            # download has served its purpose.
            storage_service.cleanup_download_image_path(project, image)

    batch_service.finish_post_processing_if_settled(batch_uid)


@dishka_task(
    slidetap_tasks,
    name="store_batch_images_to_outbox",
    queue=TaskQueue.STORING,
    priority=TaskPriority.LOW,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def store_batch_images_to_outbox(
    batch_uid: UUID | str,
    database_service: FromDishka[DatabaseService],
    batch_service: FromDishka[BatchService],
    storage_service: FromDishka[StorageService],
    schema_service: FromDishka[SchemaService],
    image_export_interface: FromDishka[ImageExportInterface],
    dicom_metadata_writer: FromDishka[DicomMetadataWriter],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Move post-processed images from the processing directory to the outbox.

    Each image is stored and set as stored one image at a time, so that a failure
    part-way through the batch cannot leave images on record in the processing
    directory they have already been moved out of, and so that a retry, which
    only selects images that are post-processed, resumes where the failed attempt
    left off.

    An image that cannot be stored, including one whose transient failure is
    not going to be retried, is set as storing failed, and the batch is not
    completed: the dataset in the outbox is missing an image, and the batch stays
    storing until the image has been retried and stored. An image left as storing
    by a failed attempt is stored again, as storing an already stored image is a
    no-op.
    """
    if isinstance(batch_uid, str):
        batch_uid = UUID(batch_uid)
    logger.info(f"Storing batch {batch_uid} images to outbox")

    with database_service.get_session(commit=False) as session:
        database_batch = database_service.get_batch(session, batch_uid)
        # Checked before any image is set as storing, and for the batch as a
        # whole: a task queued before a deploy can be for a root that is no
        # longer editable.
        refusal = schema_service.change_refusal(database_batch)
        if refusal is not None:
            logger.warning(f"Batch {batch_uid} is not stored: {refusal}.")
            batch_service.set_as_failed(
                database_batch,
                session,
                message=f"The project cannot be changed: {refusal}.",
            )
            return
        root = schema_service.root_of(database_batch)
        project = database_batch.project.model
        dataset = database_service.get_dataset(session, project.dataset_uid).model
        # Into the batch's own bundle, if it is stored on its own.
        bundled_batch = database_batch.model if database_batch.stored_alone else None

        image_models = []
        for image_schema in root.images.values():
            for database_image in database_service.get_images(
                session,
                schema=image_schema,
                batch=batch_uid,
                selected=True,
                status_filter=[ImageStatus.POST_PROCESSED, ImageStatus.STORING],
            ):
                image_models.append(database_image.model)

    for image_model in image_models:
        with database_service.get_session() as session:
            database_image = database_service.get_image(session, image_model.uid)
            database_image.set_as_storing()
        try:
            _store_image(
                image_model,
                project,
                dataset,
                storage_service,
                image_export_interface,
                dicom_metadata_writer,
                bundled_batch,
            )
            # For the files without one, outside the session, as reading them
            # takes long.
            storage_service.checksum_stored_image(image_model)
            with database_service.get_session() as session:
                database_image = database_service.get_image(session, image_model.uid)
                database_image.folder_path = image_model.folder_path
                database_image.thumbnail_path = image_model.thumbnail_path
                database_image.metadata_digest = image_model.metadata_digest
                database_image.files.clear()
                for image_file in image_model.files:
                    stored_file = DatabaseImageFile(
                        database_image, image_file.filename, image_file.checksum
                    )
                    session.add(stored_file)
                    database_image.files.add(stored_file)
                database_image.set_as_stored()
        except Exception as exception:
            if will_retry(exception):
                raise
            logger.error(f"Failed to store image {image_model.uid}", exc_info=True)
            _fail_image(
                database_service,
                image_model.uid,
                exception,
                DatabaseImage.set_as_storing_failed,
                ImageStatus.STORING_FAILED,
            )

    with database_service.get_session() as session:
        database_batch = database_service.get_batch(session, batch_uid)
        failed_image = batch_service.image_that_failed_to_store(database_batch, session)
        if failed_image is not None:
            # The dataset in the outbox is missing an image, and the batch is thus
            # not complete. It stays storing, to be stored again once the image
            # that failed has been retried, or excluded from the batch.
            logger.warning(
                f"Batch {batch_uid} not completed, image {failed_image.uid} failed "
                f"to store. Retry the image to store it, or deselect it to complete "
                f"the batch without it."
            )
            return
        batch_service.set_as_completed(database_batch, session=session)


def _store_image(
    image: Image,
    project: Project,
    dataset: Dataset,
    storage_service: StorageService,
    image_export_interface: ImageExportInterface,
    dicom_metadata_writer: DicomMetadataWriter,
    batch: Batch | None = None,
) -> None:
    """Store the image in the outbox, updating its paths, files and digest.

    Into the bundle of the batch where one is given, else that of the project.

    What goes in the files is asked for again here rather than trusted from the
    export: the items it was read from have been curated since. The files are
    written again only where what they say has changed since they were written,
    and a digest that could not be taken counts as changed. Unchanged, or where
    an export format carries no metadata, the files are moved across as they
    are. The metadata is written over what the image file said about itself;
    where that was not kept, as for an image converted before it was, there is
    nothing to write it over, and the files are moved as they are.

    An image stored by an attempt that did not get to record it is taken up as
    it was stored, see ``StorageService.recover_stored_image``.
    """
    if storage_service.recover_stored_image(project, image, dataset, batch):
        return
    base = dicom_metadata_writer.recorded(image.source_metadata)
    metadata = (
        None
        if base is None
        else image_export_interface.create_export_metadata(image, base)
    )
    digest = None if metadata is None else dicom_metadata_writer.digest(metadata)
    unchanged = digest is not None and digest == image.metadata_digest
    if metadata is None or unchanged:
        storage_service.store_image_to_outbox(project, image, dataset, batch)
    else:
        source = Path(image.folder_path or "")
        with storage_service.stage_image_in_outbox(
            project, image, dataset, batch
        ) as staged:
            written_files = dicom_metadata_writer.resave(source, staged, metadata)
        # DICOM names its files after the instances in them, and the instances
        # written are new ones, so the files that were stored are not the files
        # that were processed.
        image.files = [
            ImageFile(uid=uuid4(), filename=_filename_in(file, staged))
            for file in written_files
        ]
    image.metadata_digest = digest


def _filename_in(file: Path, folder: Path) -> str:
    """The name of a file written into a folder, relative to the folder.

    Both are resolved first: the writer hands back absolute paths, and a folder
    configured without a drive, such as ``/mnt/c/...`` on Windows, is only
    absolute once resolved.
    """
    return str(file.resolve().relative_to(folder.resolve()))


@dishka_task(
    slidetap_tasks,
    name="remap_batch_attributes",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.HIGH,
    retry=_TRANSIENT_RETRY,
)
def remap_batch_attributes(
    batch_uid: UUID | str,
    mapper_service: FromDishka[MapperService],
) -> None:
    """Re-apply the project's mappers to every attribute in a batch.

    Idempotent: re-running yields the same result as long as the mapping
    rules are unchanged, so redelivery is safe.
    """
    if isinstance(batch_uid, str):
        batch_uid = UUID(batch_uid)
    logger.info(f"Remapping attributes in batch {batch_uid}")
    try:
        mapper_service.remap_batch(batch_uid)
    except NotAllowedActionError as exception:
        # The project can no longer be edited: what is remapped is left as it
        # is, and running it again changes nothing.
        logger.warning(f"Remapping batch {batch_uid} was refused: {exception}")


@dishka_task(
    slidetap_tasks,
    name="remap_dataset_attributes",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.HIGH,
    retry=_TRANSIENT_RETRY,
)
def remap_dataset_attributes(
    dataset_uid: UUID | str,
    mapper_service: FromDishka[MapperService],
) -> None:
    """Re-apply the project's mappers to every attribute in a dataset."""
    if isinstance(dataset_uid, str):
        dataset_uid = UUID(dataset_uid)
    logger.info(f"Remapping attributes in dataset {dataset_uid}")
    try:
        mapper_service.remap_dataset(dataset_uid)
    except NotAllowedActionError as exception:
        # The project can no longer be edited: what is remapped is left as it
        # is, and running it again changes nothing.
        logger.warning(f"Remapping dataset {dataset_uid} was refused: {exception}")


@dishka_task(
    slidetap_tasks,
    name="delete_batch",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def delete_batch(
    batch_uid: UUID | str,
    batch_service: FromDishka[BatchService],
    database_service: FromDishka[DatabaseService],
    storage_service: FromDishka[StorageService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Delete a batch marked as deleting, rows first and then files.

    Idempotent under redelivery: the rows go in one transaction, so a run
    that was cut short left the batch as it was, still marked, and a run
    after one that finished finds no batch to delete. A delete that fails,
    including one whose transient failure is not going to be retried, marks
    the batch as failed with the reason, and marking it as deleting again
    reruns it.

    The files go after the commit, so that a worker dying part-way leaves
    files without rows, which is only disk, rather than rows without files.
    """
    if isinstance(batch_uid, str):
        batch_uid = UUID(batch_uid)
    with database_service.get_session() as session:
        database_batch = database_service.get_optional_batch(session, batch_uid)
        if database_batch is None:
            logger.info(f"Batch {batch_uid} is already deleted.")
            return
        if not database_batch.deleting:
            logger.info(
                f"Batch {batch_uid} is {database_batch.status}, not deleting; "
                "leaving it."
            )
            return
        project = database_batch.project.model
    logger.info(f"Deleting batch {batch_uid}")
    try:
        image_paths = batch_service.delete(batch_uid)
    except Exception as exception:
        if will_retry(exception):
            raise
        logger.error(f"Failed to delete batch {batch_uid}", exc_info=True)
        batch_service.set_as_failed(batch_uid, message=f"Delete failed: {exception}")
        return
    storage_service.cleanup_image_files(project, image_paths)
    logger.info(
        f"Deleted batch {batch_uid} and the files of {len(image_paths)} images."
    )


@dishka_task(
    slidetap_tasks,
    name="delete_project",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def delete_project(
    project_uid: UUID | str,
    project_service: FromDishka[ProjectService],
    database_service: FromDishka[DatabaseService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Delete a project marked as deleting, with everything it holds.

    Idempotent the same way as :func:`delete_batch`. A delete that fails,
    including one whose transient failure is not going to be retried, marks
    the project as failed, and marking it as deleting again reruns it.
    """
    if isinstance(project_uid, str):
        project_uid = UUID(project_uid)
    with database_service.get_session() as session:
        database_project = database_service.get_optional_project(session, project_uid)
        if database_project is None:
            logger.info(f"Project {project_uid} is already deleted.")
            return
        if not database_project.deleting:
            logger.info(
                f"Project {project_uid} is {database_project.status}, not "
                "deleting; leaving it."
            )
            return
    logger.info(f"Deleting project {project_uid}")
    try:
        project_service.delete(project_uid)
    except Exception as exception:
        if will_retry(exception):
            raise
        logger.error(f"Failed to delete project {project_uid}", exc_info=True)
        project_service.set_as_failed(
            project_uid, message=f"Delete failed: {exception}"
        )


@dishka_task(
    slidetap_tasks,
    name="process_metadata_export",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def process_metadata_export(
    project_id: UUID | str,
    metadata_export_interface: FromDishka[MetadataExportInterface],
    project_service: FromDishka[ProjectService],
    database_service: FromDishka[DatabaseService],
    schema_service: FromDishka[SchemaService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Export the metadata of a project that is exporting.

    An export that fails, including one whose transient failure is not going
    to be retried, sets the project back as completed, so that it can be
    exported again.
    """
    if isinstance(project_id, str):
        project_id = UUID(project_id)
    logger.info(f"Exporting metadata for project {project_id}")
    with database_service.get_session() as session:
        database_project = database_service.get_project(session, project_id)
        if not database_project.exporting:
            return
        refusal = schema_service.change_refusal(database_project)
        if refusal is not None:
            logger.warning(f"Project {project_id} is not exported: {refusal}.")
            project_service.revert_export(
                database_project, session, message=f"Not exported: {refusal}"
            )
            return
        try:
            metadata_export_interface.export(
                database_project.model, database_project.dataset.model
            )
            project_service.set_as_export_complete(database_project, session)
        except Exception as exception:
            if will_retry(exception):
                raise
            logger.error(
                f"Failed to export metadata for project {project_id}", exc_info=True
            )
            project_service.revert_export(
                database_project, session, message=f"Export failed: {exception}"
            )


@dishka_task(
    slidetap_tasks,
    name="process_batch_metadata_export",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def process_batch_metadata_export(
    batch_uid: UUID | str,
    metadata_export_interface: FromDishka[MetadataExportInterface],
    batch_service: FromDishka[BatchService],
    database_service: FromDishka[DatabaseService],
    schema_service: FromDishka[SchemaService],
    application_policy: FromDishka[ApplicationPolicy],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Export the metadata of an exporting batch into its own bundle.

    A failed export, including a transient failure that will not be retried,
    reverts the batch to completed so it can be exported again. So does a
    refusal, as something outside the batch may have changed since.
    """
    if isinstance(batch_uid, str):
        batch_uid = UUID(batch_uid)
    logger.info(f"Exporting metadata for batch {batch_uid}")
    with database_service.get_session() as session:
        database_batch = database_service.get_batch(session, batch_uid)
        if not database_batch.exporting:
            return
        refusal = schema_service.change_refusal(database_batch)
        if refusal is None and not application_policy.allows_batch_export:
            refusal = "this application does not export a batch on its own"
        if refusal is None:
            refusal = metadata_export_interface.batch_export_refusal(
                database_batch.model
            )
        if refusal is not None:
            logger.warning(f"Batch {batch_uid} is not exported: {refusal}")
            batch_service.revert_export(
                database_batch, session, message=f"Not exported: {refusal}"
            )
            return
        project = database_batch.project
        try:
            metadata_export_interface.export_batch(
                project.model, project.dataset.model, database_batch.model
            )
            batch_service.set_as_exported(database_batch, session)
        except Exception as exception:
            if will_retry(exception):
                raise
            logger.error(
                f"Failed to export metadata for batch {batch_uid}", exc_info=True
            )
            batch_service.revert_export(
                database_batch, session, message=f"Export failed: {exception}"
            )


@dishka_task(
    slidetap_tasks,
    name="plan_schema_migration",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
)
def plan_schema_migration(
    project_uid: UUID | str,
    migration_service: FromDishka[MigrationService],
) -> None:
    """Plan the migration of a project to another root schema: run it without
    saving, and store what the curator resolves.

    Not retried: a migration that fails is set as failed, and can be reverted.
    """
    if isinstance(project_uid, str):
        project_uid = UUID(project_uid)
    logger.info(f"Planning the migration of project {project_uid}")
    try:
        migration_service.plan(project_uid)
    except Exception as exception:
        logger.error(
            f"Failed to plan the migration of project {project_uid}", exc_info=True
        )
        migration_service.fail(project_uid, str(exception))


@dishka_task(
    slidetap_tasks,
    name="complete_schema_migration",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.NORMAL,
)
def complete_schema_migration(
    project_uid: UUID | str,
    migration_service: FromDishka[MigrationService],
) -> None:
    """Complete the curated migration of a project to another root schema, in
    one transaction, and set the project back to the status it had.

    Not retried: a migration that fails has changed nothing, is set as failed,
    and can be reverted.
    """
    if isinstance(project_uid, str):
        project_uid = UUID(project_uid)
    logger.info(f"Completing the migration of project {project_uid}")
    try:
        migration_service.complete(project_uid)
    except Exception as exception:
        logger.error(
            f"Failed to complete the migration of project {project_uid}",
            exc_info=True,
        )
        migration_service.fail(project_uid, str(exception))


@dishka_task(
    slidetap_tasks,
    name="process_metadata_import",
    queue=TaskQueue.METADATA,
    priority=TaskPriority.LOW,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def process_metadata_import(
    batch_uid: UUID | str,
    search_parameters: Any,
    metadata_import_interface: FromDishka[MetadataImportInterface],
    database_service: FromDishka[DatabaseService],
    batch_service: FromDishka[BatchService],
    item_service: FromDishka[ItemService],
    search_item_service: FromDishka[MetadataSearchItemService],
    schema_service: FromDishka[SchemaService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Drive the metadata search for a batch.

    For each ``MetadataSearchResult`` yielded by the importer, create one
    search-item row. Failures are recorded as FAILED with no items
    persisted; successful units have their items persisted in dependency
    order with a per-unit commit (rollback isolated to that unit on
    persist error).

    A search that fails sets the batch as failed, unless the failure has the
    task retried, which leaves the batch searching for the retry. A search run
    again, retried or recovered from a worker that died, skips the results an
    earlier attempt imported and records the others on the rows that attempt
    created, see :meth:`MetadataSearchItemService.create_or_resume`.
    """
    if isinstance(batch_uid, str):
        batch_uid = UUID(batch_uid)
    logger.info(f"Importing metadata for batch {batch_uid}")
    with database_service.get_session() as session:
        database_batch = database_service.get_batch(session, batch_uid)
        if not database_batch.metadata_searching:
            return
        refusal = schema_service.change_refusal(database_batch)
        if refusal is not None:
            batch_service.set_as_failed(
                database_batch,
                session,
                message=f"The project cannot be changed: {refusal}.",
            )
            return
        batch = database_batch.model
        dataset = database_batch.project.dataset.model
        mappers = [
            mapper.model
            for group in database_batch.project.mapper_groups
            for mapper in group.mappers
        ]

    try:
        results = metadata_import_interface.search(batch, dataset, search_parameters)
        for result in results:
            with database_service.get_session() as session:
                search_item = search_item_service.create_or_resume(
                    batch_uid=batch_uid,
                    identifier=result.identifier,
                    schema_uid=result.schema_uid,
                    search_parameters=result.search_parameters,
                    session=session,
                )
                if search_item is None:
                    logger.info(
                        f"Skipping search result {result.identifier}: imported by "
                        f"an earlier attempt."
                    )
                    continue
                if result.is_failure:
                    search_item_service.mark_failed(
                        search_item,
                        result.failure_message or "Import failed",
                        session=session,
                    )
                    session.commit()
                    continue

                existing = None
                if result.item_uid is not None:
                    existing = database_service.get_optional_item(
                        session, result.item_uid
                    )
                if existing is None:
                    existing = database_service.get_optional_item_by_identifier(
                        session,
                        result.identifier,
                        result.schema_uid,
                        dataset.uid,
                    )
                if existing is not None:
                    search_item_service.mark_complete(
                        search_item, existing.uid, session=session
                    )
                    logger.info(
                        f"Skipping search result {result.identifier}: item "
                        f"already in dataset (uid {existing.uid})."
                    )
                    session.commit()
                    continue

                try:
                    with session.begin_nested():
                        result_item_uid = item_service.add_search_result(
                            result, mappers, session=session
                        )
                        search_item_service.mark_complete(
                            search_item, result_item_uid, session=session
                        )
                except TransientTaskError:
                    raise
                except Exception as exception:
                    logger.error(
                        f"Failed to persist search result {result.identifier} "
                        f"in batch {batch_uid}",
                        exc_info=True,
                    )
                    search_item_service.mark_failed(
                        search_item, str(exception), session=session
                    )
                session.commit()
        with database_service.get_session() as session:
            database_batch = database_service.get_batch(session, batch_uid)
            batch_service.set_as_search_complete(database_batch, session)
    except Exception as exception:
        if will_retry(exception):
            raise
        logger.error(f"Failed to import metadata for batch {batch_uid}", exc_info=True)
        with database_service.get_session() as session:
            database_batch = database_service.get_batch(session, batch_uid)
            batch_service.set_as_failed(
                database_batch, session, message=f"Metadata search failed: {exception}"
            )


@dishka_task(
    slidetap_tasks,
    name="retry_metadata_search_item",
    queue=TaskQueue.METADATA,
    priority=TaskPriority.HIGH,
    inject_will_retry=True,
    retry=_TRANSIENT_RETRY,
)
def retry_metadata_search_item(
    search_item_uid: UUID | str,
    metadata_import_interface: FromDishka[MetadataImportInterface],
    database_service: FromDishka[DatabaseService],
    item_service: FromDishka[ItemService],
    search_item_service: FromDishka[MetadataSearchItemService],
    schema_service: FromDishka[SchemaService],
    will_retry: Callable[[BaseException], bool] = _not_retried,
) -> None:
    """Re-run metadata import for a single previously-failed search item.

    A failure sets the search item as failed again, unless it has the task
    retried.
    """
    if isinstance(search_item_uid, str):
        search_item_uid = UUID(search_item_uid)
    logger.info(f"Retrying metadata search item {search_item_uid}")
    with database_service.get_session() as session:
        database_search_item = session.get(DatabaseMetadataSearchItem, search_item_uid)
        if database_search_item is None:
            logger.warning(f"Search item {search_item_uid} not found for retry")
            return
        database_batch = database_service.get_batch(
            session, database_search_item.batch_uid
        )
        refusal = schema_service.change_refusal(database_batch)
        if refusal is not None:
            search_item_service.mark_failed(
                database_search_item,
                f"The project cannot be changed: {refusal}.",
                session=session,
            )
            return
        search_item = database_search_item.model
        batch = database_batch.model
        dataset = database_batch.project.dataset.model
        mappers = [
            mapper.model
            for group in database_batch.project.mapper_groups
            for mapper in group.mappers
        ]

    try:
        result = metadata_import_interface.retry_item(search_item, batch, dataset)
    except Exception as exception:
        if will_retry(exception):
            raise
        logger.error(
            f"Hard failure retrying search item {search_item_uid}", exc_info=True
        )
        with database_service.get_session() as session:
            search_item_service.mark_failed(
                search_item_uid, str(exception), session=session
            )
            session.commit()
        return

    with database_service.get_session() as session:
        if result.is_failure:
            search_item_service.mark_failed(
                search_item_uid,
                result.failure_message or "Import failed",
                session=session,
            )
        else:
            try:
                with session.begin_nested():
                    item_uid = item_service.add_search_result(
                        result, mappers, session=session
                    )
                    search_item_service.mark_complete(
                        search_item_uid, item_uid, session=session
                    )
            except Exception as exception:
                if will_retry(exception):
                    raise
                logger.error(
                    f"Failed to persist retry result for search item {search_item_uid}",
                    exc_info=True,
                )
                search_item_service.mark_failed(
                    search_item_uid, str(exception), session=session
                )
        session.commit()


_RECOVERY_CRON = "*/5 * * * *"
"""Run periodic self-healing every 5 minutes."""


_STALLED_RECOVERY_MARGIN = 4


_RECOVERY_LOCK = "retry_stalled_jobs"
"""Shared ``lock`` and ``queueing_lock`` for the recovery task.

``queueing_lock`` allows at most one run waiting in ``todo``; ``lock`` allows at
most one run in ``doing``. Together they keep back-filled or overlapping ticks
from executing in parallel, so two recovery runs can't race each other on
``retry_job``.
"""


@slidetap_tasks.periodic(cron=_RECOVERY_CRON)
@dishka_task(
    slidetap_tasks,
    name="retry_stalled_jobs",
    queue=TaskQueue.DEFAULT,
    priority=TaskPriority.HIGH,
    lock=_RECOVERY_LOCK,
    queueing_lock=_RECOVERY_LOCK,
)
async def retry_stalled_jobs(
    timestamp: int,
    database_service: FromDishka[DatabaseService],
    config: FromDishka[TaskConfig],
    app: FromDishka[TaskApp],
) -> None:
    """Re-queue jobs whose worker has gone silent.

    Uses Procrastinate's worker heartbeat: any job in ``doing`` whose
    worker hasn't beat for ``_STALLED_RECOVERY_MARGIN ×
    stalled_worker_timeout`` is treated as abandoned. Image
    tasks need their domain status reset first because their entry
    guards bail on in-progress status.

    Each job is recovered on its own: one whose status cannot be reset is
    still retried, and one that cannot be retried is logged, so that neither
    keeps the other stalled jobs from being recovered.
    """
    threshold = _STALLED_RECOVERY_MARGIN * config.stalled_worker_timeout
    stalled = list(
        await app.job_manager.get_stalled_jobs(seconds_since_heartbeat=threshold)
    )
    if not stalled:
        return
    logger.warning(f"Recovering {len(stalled)} stalled job(s).")
    for job in stalled:
        try:
            _reset_state_for_stalled_job(database_service, job)
        except Exception:
            logger.error(
                f"Failed to reset the state of stalled job {job.id}.", exc_info=True
            )
        try:
            await app.job_manager.retry_job(job)
        except Exception:
            logger.error(f"Failed to retry stalled job {job.id}.", exc_info=True)


def _reset_state_for_stalled_job(
    database_service: DatabaseService, job: TaskJob
) -> None:
    """Reset domain status so the retried job's entry guard doesn't bail.

    An image that no longer exists has nothing to reset.
    """
    short_name = (job.task_name or "").rsplit(":", 1)[-1]
    kwargs = job.task_kwargs or {}

    if short_name in ("download_and_pre_process_image", "post_process_image"):
        image_uid_str = kwargs.get("image_uid")
        if not isinstance(image_uid_str, str):
            return
        with database_service.get_session() as session:
            image = database_service.get_optional_image(session, UUID(image_uid_str))
            if image is None:
                return
            if image.status == ImageStatus.DOWNLOADING:
                image.reset_as_not_started()
            elif image.status == ImageStatus.PRE_PROCESSING:
                image.reset_as_downloaded()
            elif image.status == ImageStatus.POST_PROCESSING:
                image.reset_as_pre_processed()
