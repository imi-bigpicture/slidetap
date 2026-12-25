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

"""FastAPI router for handling batches and items in batches."""

import logging
from collections.abc import Iterable
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import (
    DishkaRoute,
    FromDishka,
)
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi import File as FlaskFile

from slidetap.external_interfaces import FileParseError
from slidetap.model import (
    Batch,
    BatchCreate,
    BatchStatus,
    BatchStoringProgress,
    File,
    NotAllowedActionError,
    NotFoundError,
    ProjectNotEditableError,
)
from slidetap.model.item_select import (
    ConflictedSearchResult,
    ItemSelectResult,
    RestoreDeletedDependencies,
)
from slidetap.model.validation import BatchValidation
from slidetap.model.verification import (
    BatchVerification,
    VerificationDecision,
    VerificationEntry,
    VerificationRound,
    VerificationRoundCreate,
)
from slidetap.orchestration import (
    DeletionService,
    ImagePipelineService,
    MetadataExportService,
    MetadataImportService,
    RemapService,
)
from slidetap.services import (
    BatchService,
    ItemService,
    ValidationService,
    VerificationService,
)
from slidetap.task import Scheduler
from slidetap.web.routers.dependencies import create_logger_dependency
from slidetap.web.routers.responses import StatusResponse
from slidetap.web.services.login_service import require_valid_token

Logger = Annotated[logging.Logger, Depends(create_logger_dependency(__name__))]

batch_router = APIRouter(
    prefix="/api/batches",
    tags=["batch"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_valid_token)],
)


@batch_router.post("/create")
def create_batch(
    batch: BatchCreate,
    batch_service: FromDishka[BatchService],
    logger: Logger,
) -> Batch:
    """Create a batch based on parameters in request body.

    Parameters
    ----------
    batch: BatchCreate
        Batch data to create

    Returns
    ----------
    Batch
        Response with created batch's data.
    """
    try:
        created_batch = batch_service.create(batch)
        logger.debug(f"Created batch {created_batch.uid}")
        return created_batch
    except ValueError as exception:
        logger.error("Failed to create batch due to error", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Failed to create batch"
        ) from exception


@batch_router.get("")
def get_batches(
    batch_service: FromDishka[BatchService],
    project_uid: UUID | None = Query(None),
    status: BatchStatus | None = Query(None),
) -> Iterable[Batch]:
    """Get status of registered batches.

    Parameters
    ----------
    project_uid: UUID | None
        Filter by project UID
    status: BatchStatus | None
        Filter by batch status

    Returns
    ----------
    Iterable[Batch]
        List of registered batches
    """
    batches = batch_service.get_all(
        project_uid=project_uid,
        status=status,
    )
    return batches


@batch_router.post("/batch/{batch_uid}")
def update_batch(
    batch_uid: UUID,
    batch: Batch,
    batch_service: FromDishka[BatchService],
    logger: Logger,
) -> Batch:
    """Update batch specified by id with data from request body.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch to update
    batch: Batch
        Batch data to update

    Returns
    ----------
    Batch
        Updated batch data if successful.
    """
    if batch.uid != batch_uid:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f"Batch uid {batch.uid} does not match path uid {batch_uid}",
        )
    try:
        updated_batch = batch_service.update(batch)
        if updated_batch is None:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND, detail="Batch not found"
            )
        logger.debug(f"Updated batch {updated_batch.uid}, {updated_batch.name}")
        return updated_batch
    except ValueError as exception:
        logger.error("Failed to update batch due to error", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Failed to update batch"
        ) from exception


@batch_router.post("/batch/{batch_uid}/uploadFile")
def upload_batch_file(
    batch_uid: UUID,
    metadata_import_service: FromDishka[MetadataImportService],
    logger: Logger,
    file: UploadFile = FlaskFile(...),
) -> Batch:
    """Search for metadata and images for batch specified by id
    using search criteria specified in uploaded file.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch to search.
    file: UploadFile
        File containing search criteria

    Returns
    ----------
    Batch
        Batch data if successful.
    """
    if file.filename is None or file.content_type is None:
        logger.error("Uploaded file is missing filename or content type")
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail="Invalid file upload"
        )
    try:
        batch = metadata_import_service.search(
            batch_uid, File(file.filename, file.content_type, file.file)
        )
        if batch is None:
            logger.error(f"No batch found with uid {batch_uid}.")
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND, detail="Batch not found"
            )
        return batch
    except NotAllowedActionError as exception:
        logger.info(f"Refused search of batch {batch_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    except FileParseError as exception:
        logger.info(f"Refused uploaded file for batch {batch_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exception)
        ) from exception
    except ValueError as exception:
        # Anything else is the server's own: said in the log, not to the caller.
        logger.error(
            f"Failed to start metadata search for batch {batch_uid}", exc_info=True
        )
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Failed to start metadata search",
        ) from exception


@batch_router.post("/batch/{batch_uid}/pre_process")
def pre_process(
    batch_uid: UUID,
    image_pipeline_service: FromDishka[ImagePipelineService],
    logger: Logger,
) -> Batch:
    """Preprocess images for batch specified by id.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        Batch data if successful.
    """
    logger.info(f"Pre-processing batch {batch_uid}.")
    try:
        batch = image_pipeline_service.pre_process_batch(batch_uid)
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if batch is None:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Batch not found")
    return batch


@batch_router.post("/batch/{batch_uid}/process")
def process(
    batch_uid: UUID,
    image_pipeline_service: FromDishka[ImagePipelineService],
    logger: Logger,
) -> Batch:
    """Start batch specified by id. Accepts selected items in
     batch and start downloading images.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        Batch data if successful.
    """
    logger.info(f"Processing batch {batch_uid}.")
    try:
        batch = image_pipeline_service.export(batch_uid)
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if batch is None:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Batch not found")
    return batch


@batch_router.post("/batch/{batch_uid}/complete")
def complete(
    batch_uid: UUID,
    batch_service: FromDishka[BatchService],
    logger: Logger,
) -> Batch:
    """Finish curating the batch specified by id.

    Everything in the batch has to be valid, or taken out of the project. What
    is left is locked, and stays that way unless the batch is reopened. The
    images go to the outbox when the project is completed, not here.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        Batch data if successful.
    """
    logger.info(f"Completing curation of batch {batch_uid}.")
    try:
        return batch_service.set_as_locked(batch_uid)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exception)
        ) from exception


@batch_router.get("/batch/{batch_uid}/verification")
async def get_verification(
    batch_uid: UUID,
    verification_service: FromDishka[VerificationService],
    logger: Logger,
) -> BatchVerification:
    """How verifying the batch stands: what was drawn, what was decided, and
    what holds the batch back from being locked.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    BatchVerification
        Not verified, and otherwise empty, where the schema of the project
        declares no verification.
    """
    logger.debug(f"Get verification of batch {batch_uid}.")
    return verification_service.get(batch_uid)


@batch_router.post("/batch/{batch_uid}/verification/rounds")
async def draw_verification_round(
    batch_uid: UUID,
    request: VerificationRoundCreate,
    verification_service: FromDishka[VerificationService],
    logger: Logger,
) -> VerificationRound:
    """Draw review units of the batch at random to verify.

    Answers with conflict where the batch is not verified, is not ready to be,
    has nothing left to draw, or another draw took the same units first.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.
    request: VerificationRoundCreate
        How many to draw, from which units, and with what seed.

    Returns
    ----------
    VerificationRound
        The round drawn.
    """
    logger.info(f"Drawing units of batch {batch_uid} to verify.")
    try:
        return verification_service.draw(batch_uid, request)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception


@batch_router.post("/verification/{entry_uid}")
async def decide_verification(
    entry_uid: UUID,
    decision: VerificationDecision,
    verification_service: FromDishka[VerificationService],
    logger: Logger,
) -> VerificationEntry:
    """Pass or fail a unit drawn for verification.

    Failing needs a reason, and raises it as an issue on the unit. Answers with
    conflict where the batch cannot be verified now, or the unit has been taken
    out of the project.

    Parameters
    ----------
    entry_uid: UUID
        Id of the entry of the unit, as the batch's verification lists it.
    decision: VerificationDecision
        Whether it passes, and why not where it fails.

    Returns
    ----------
    VerificationEntry
        The entry as it now stands.
    """
    logger.info(f"Deciding {decision.verdict.name} on verification {entry_uid}.")
    try:
        return verification_service.decide(entry_uid, decision)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception


@batch_router.post("/batch/{batch_uid}/reopen")
def reopen(
    batch_uid: UUID,
    batch_service: FromDishka[BatchService],
    logger: Logger,
) -> Batch:
    """Take a curated batch back into curation, unlocking what it holds."""
    logger.info(f"Reopening batch {batch_uid}.")
    try:
        return batch_service.reopen(batch_uid)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exception)
        ) from exception


@batch_router.get("/batch/{batch_uid}/conflicts")
def get_conflicts(
    batch_uid: UUID,
    item_service: FromDishka[ItemService],
) -> list[ConflictedSearchResult]:
    """Search results of the batch whose items depend on items deleted in
    other batches.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    list[ConflictedSearchResult]
        The search results, each with the deleted items it depends on.
    """
    return item_service.conflicts(batch_uid)


@batch_router.post("/batch/{batch_uid}/conflicts/restore-dependencies")
def restore_deleted_dependencies(
    batch_uid: UUID,
    value: RestoreDeletedDependencies,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> ItemSelectResult:
    """Restore the deleted items that search results of the batch depend on,
    with the items that depend on them.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch the search results are of.
    value: RestoreDeletedDependencies
        The search results' items.

    Returns
    ----------
    ItemSelectResult
        What restoring changed, or would change for a dry run.
    """
    logger.info(
        f"Restoring what {len(value.item_uids)} conflicted search result(s) of "
        f"batch {batch_uid} depend on{' (dry run)' if value.dry_run else ''}."
    )
    try:
        return item_service.restore_deleted_dependencies(batch_uid, value)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception


@batch_router.post("/batch/{batch_uid}/store")
def store_alone(
    batch_uid: UUID,
    metadata_export_service: FromDishka[MetadataExportService],
    logger: Logger,
) -> Batch:
    """Store the images of a locked batch into a bundle of its own.

    Step one of two, see `export_alone`. After this the batch cannot be
    reopened. Calling it again while storing resumes storing.

    Refused (409) if the batch cannot be exported on its own, is not locked, or
    a batch of the project is stored with the project.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        The batch, storing.
    """
    logger.info(f"Storing batch {batch_uid} on its own.")
    try:
        return metadata_export_service.store_batch(batch_uid)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    except Exception as exception:
        # The batch is left storing; storing it again requeues it.
        logger.error(f"Failed to queue storing of batch {batch_uid}", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Failed to queue storing the batch, store it again",
        ) from exception


@batch_router.post("/batch/{batch_uid}/export")
def export_alone(
    batch_uid: UUID,
    metadata_export_service: FromDishka[MetadataExportService],
    logger: Logger,
) -> Batch:
    """Export the metadata of a batch stored on its own into its bundle.

    Refused (409) if the batch is not wholly stored on its own, or cannot be
    exported on its own.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        The batch, exporting.
    """
    logger.info(f"Exporting batch {batch_uid} on its own.")
    try:
        return metadata_export_service.export_batch(batch_uid)
    except ProjectNotEditableError:
        # Refused with 409, as on every endpoint.
        raise
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception


@batch_router.get("/batch/{batch_uid}")
def get_batch(
    batch_uid: UUID,
    batch_service: FromDishka[BatchService],
) -> Batch:
    """Get status of batch specified by id.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    Batch
        Batch data.
    """
    batch = batch_service.get(batch_uid)
    if batch is None:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Batch not found")
    return batch


@batch_router.post("/batch/{batch_uid}/remap")
def remap_batch(
    batch_uid: UUID,
    remap_service: FromDishka[RemapService],
    logger: Logger,
) -> StatusResponse:
    """Schedule a remap of every attribute in the batch.

    Refused unless the batch is searched, pre-processed or processed, in a
    project that can be changed. The work itself runs in a background task;
    the response returns immediately.
    """
    try:
        remap_service.remap_batch(batch_uid)
    except NotFoundError as exception:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Batch not found"
        ) from exception
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    except Exception as exception:
        logger.error(f"Failed to schedule remap of batch {batch_uid}", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Failed to schedule the remap, try again",
        ) from exception
    return StatusResponse(status="scheduled")


@batch_router.delete("/batch/{batch_uid}")
def delete_batch(
    batch_uid: UUID,
    deletion_service: FromDishka[DeletionService],
    logger: Logger,
) -> StatusResponse:
    """Schedule the deletion of the batch specified by id.

    The batch is marked as deleting and the work runs in a background task;
    the response returns immediately. The batch is listed as deleting until
    the task has removed it. Refused for the default batch, for a batch a
    worker holds, and for a curated batch.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch.

    Returns
    ----------
    StatusResponse
        Scheduled status if successful.
    """
    try:
        deletion_service.delete_batch(batch_uid)
    except NotFoundError as exception:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="Batch not found"
        ) from exception
    except NotAllowedActionError as exception:
        logger.info(f"Refused deletion of batch {batch_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    except Exception as exception:
        # The batch stays marked as deleting, and deleting it again schedules
        # the deletion again.
        logger.error(f"Failed to schedule deletion of batch {batch_uid}", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Failed to schedule the deletion, delete the batch again",
        ) from exception
    return StatusResponse(status="scheduled")


@batch_router.get("/batch/{batch_uid}/storing")
def get_storing_progress(
    batch_uid: UUID,
    batch_service: FromDishka[BatchService],
    scheduler: FromDishka[Scheduler],
) -> BatchStoringProgress:
    """How far storing the images of a batch to the outbox has come.

    Parameters
    ----------
    batch_uid: UUID
        Id of the batch.

    Returns
    ----------
    BatchStoringProgress
        How many images the batch stores, how many are stored, how many
        failed, and whether storing it is queued or running.
    """
    progress = batch_service.get_storing_progress(batch_uid)
    return progress.model_copy(
        update={"running": scheduler.storing_is_queued(batch_uid)}
    )


@batch_router.get("/batch/{batch_uid}/validation")
def get_validation(
    batch_uid: UUID,
    validation_service: FromDishka[ValidationService],
    logger: Logger,
) -> BatchValidation:
    """Get validation of batch specified by id.

    Parameters
    ----------
    batch_uid: UUID
        Id of batch to get validation of.

    Returns
    ----------
    BatchValidation
        Validation data if successful.
    """
    validation = validation_service.get_validation_for_batch(batch_uid)
    logger.debug(f"Validation of batch {batch_uid}: {validation}")
    return validation
