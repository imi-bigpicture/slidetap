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

"""FastAPI router for handling items."""

import logging
from collections.abc import Iterable, Sequence
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from dishka.integrations.fastapi import (
    DishkaRoute,
    FromDishka,
)
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from slidetap.model import (
    AnyItem,
    ExportNotice,
    ExportPreviewFile,
    ImageGroup,
    ItemNeighbours,
    MoveAttributeRequest,
    NewChildSuggestion,
    NonValidItem,
    NotAllowedActionError,
    ReviewIssue,
    ReviewIssueSource,
    ReviewQueueItem,
    ReviewRequest,
    ReviewStatus,
    SampleForImageRequest,
    TableRequest,
)
from slidetap.model.hierarchy import HierarchyNode
from slidetap.model.item_identity import ItemIdentity
from slidetap.model.item_select import (
    ItemBulkSelect,
    ItemSelect,
    ItemSelectResult,
    SelectionTree,
    SelectionTreeRequest,
)
from slidetap.model.overview import OverviewRoot
from slidetap.orchestration import (
    ImagePipelineService,
    MetadataExportService,
)
from slidetap.services import (
    ItemService,
    MapperService,
    OverviewService,
    ReviewService,
)
from slidetap.web.routers.dependencies import create_logger_dependency
from slidetap.web.routers.login_router import require_valid_token

Logger = Annotated[logging.Logger, Depends(create_logger_dependency(__name__))]


class PreviewResponse(BaseModel):
    """Response model for item preview."""

    preview: str | None


class ExportPreviewResponse(BaseModel):
    """Response model for what the export writes for an item and what it is
    connected to."""

    files: list[ExportPreviewFile]


class ExportNoticesResponse(BaseModel):
    """Response model for the export notices of an item."""

    notices: list[ExportNotice]


class ItemsResponse(BaseModel):
    """Response model for items list with count."""

    items: list[AnyItem]
    count: int


class ItemIdentitiesResponse(BaseModel):
    """Response model for item identities keyed by UID."""

    identities: dict[str, ItemIdentity]


class ReviewIssueRequest(BaseModel):
    """What is wrong with an item, as whoever raises it puts it."""

    reason: str


class ReviewQueueResponse(BaseModel):
    """Response model for the items waiting to be reviewed."""

    items: list[ReviewQueueItem]


item_router = APIRouter(
    prefix="/api/items",
    tags=["item"],
    route_class=DishkaRoute,
    dependencies=[Depends(require_valid_token)],
)


@item_router.get("/item/{item_uid}")
def get_item(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> AnyItem:
    """Get item by ID.

    Parameters
    ----------
    item_uid: UUID
        ID of the item

    Returns
    ----------
    AnyItem
        The requested item
    """
    logger.debug(f"Get item {item_uid}.")
    item = item_service.get_optional(item_uid)
    if item is None:
        logger.error(f"Item {item_uid} not found.")
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return item


@item_router.get("/item/{item_uid}/preview")
def preview_item(
    item_uid: UUID,
    metadata_export_service: FromDishka[MetadataExportService],
    logger: Logger,
) -> PreviewResponse:
    """Return preview string for item.

    Parameters
    ----------
    item_uid: UUID
        ID of the item

    Returns
    ----------
    PreviewResponse
        Preview data for the item, without a preview where there is none.
    """
    logger.debug(f"Preview item {item_uid}.")
    return PreviewResponse(preview=metadata_export_service.preview_item(item_uid))


@item_router.get("/item/{item_uid}/export-preview")
def preview_export(
    item_uid: UUID,
    metadata_export_service: FromDishka[MetadataExportService],
    logger: Logger,
) -> ExportPreviewResponse:
    """Return what the export writes for the item and everything connected to it.

    Parameters
    ----------
    item_uid: UUID
        ID of the item

    Returns
    ----------
    ExportPreviewResponse
        One entry per file the export writes them to, none where the project
        cannot be changed.
    """
    logger.debug(f"Export preview of item {item_uid}.")
    return ExportPreviewResponse(files=metadata_export_service.preview_export(item_uid))


@item_router.get("/item/{item_uid}/export-notices")
def get_export_notices(
    item_uid: UUID,
    metadata_export_service: FromDishka[MetadataExportService],
    logger: Logger,
) -> ExportNoticesResponse:
    """Return what to know about how the item is exported.

    Parameters
    ----------
    item_uid: UUID
        ID of the item

    Returns
    ----------
    ExportNoticesResponse
        One notice for each way the item is exported otherwise than it is
        stored, none where it is exported as stored.
    """
    logger.debug(f"Export notices of item {item_uid}.")
    return ExportNoticesResponse(
        notices=metadata_export_service.export_notices(item_uid)
    )


@item_router.post("/item/{item_uid}/review")
def set_review_status(
    item_uid: UUID,
    request: ReviewRequest,
    review_service: FromDishka[ReviewService],
    logger: Logger,
) -> None:
    """Move an item to a review status.

    Reviewing is what clears a flag: there is no separate dismissal, since an
    item waved through without being looked at is what the flag exists to
    prevent. Asking for review answers with conflict: it is done by raising an
    issue on the item it is about, so that what was asked for is on record and
    can be settled.

    Reviewing a review unit that still holds something invalid answers with
    conflict, and leaves the unit flagged with what is not valid: the detail is
    that reason, so the client has something to show for the refusal.

    Parameters
    ----------
    item_uid: UUID
        ID of the item to move.
    request: ReviewRequest
        The status to move to, and why, when flagging.
    """
    logger.debug(f"Set review status of item {item_uid} to {request.status}.")
    try:
        item = review_service.set_review_status(
            item_uid, request.status, request.reason
        )
    except NotAllowedActionError as exception:
        logger.info(f"Refused to review item {item_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if item is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )


@item_router.get("/item/{item_uid}/non-valid-items")
def get_non_valid_items(
    item_uid: UUID,
    review_service: FromDishka[ReviewService],
    logger: Logger,
) -> list[NonValidItem]:
    """The items under a review unit that are not valid yet.

    What the flag on the unit refers to. Empty for an item that is not a
    review unit, and for one where everything under it is valid.

    Parameters
    ----------
    item_uid: UUID
        ID of the review unit to look under.
    """
    logger.debug(f"Get non valid items under item {item_uid}.")
    return review_service.get_non_valid_items(item_uid)


@item_router.get("/item/{item_uid}/issues")
def get_review_issues(
    item_uid: UUID,
    review_service: FromDishka[ReviewService],
    logger: Logger,
    include_resolved: bool = Query(False, alias="includeResolved"),
) -> list[ReviewIssue]:
    """What has been raised on a review unit.

    Parameters
    ----------
    item_uid: UUID
        ID of the review unit.
    include_resolved: bool
        Whether to include what has already been settled.
    """
    logger.debug(f"Get review issues on item {item_uid}.")
    return review_service.get_issues(item_uid, include_resolved)


@item_router.post("/item/{item_uid}/issues")
def raise_review_issue(
    item_uid: UUID,
    request: ReviewIssueRequest,
    review_service: FromDishka[ReviewService],
    logger: Logger,
) -> ReviewIssue:
    """Raise something wrong with an item on the review unit above it.

    Any item may be raised on, not only a review unit: a block that looks
    wrong is answered with the whole case in front of you, so the case is what
    is flagged while the issue stays about the block.

    Parameters
    ----------
    item_uid: UUID
        ID of the item the issue is about.
    request: ReviewIssueRequest
        What is wrong with it.
    """
    logger.debug(f"Raise review issue on item {item_uid}.")
    issue = review_service.raise_issue(item_uid, request.reason, ReviewIssueSource.USER)
    if issue is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found, or under no review unit",
        )
    return issue


@item_router.post("/issues/{issue_uid}/resolve")
def resolve_review_issue(
    issue_uid: UUID,
    review_service: FromDishka[ReviewService],
    logger: Logger,
) -> ReviewIssue:
    """Settle an issue, leaving it on record.

    What validation raised answers with conflict: it is settled by the item
    becoming valid or leaving the project, and nothing a reviewer decides
    changes what the item says about itself.
    """
    logger.debug(f"Resolve review issue {issue_uid}.")
    try:
        issue = review_service.resolve_issue(issue_uid)
    except NotAllowedActionError as exception:
        logger.info(f"Refused to settle issue {issue_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if issue is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Review issue {issue_uid} not found",
        )
    return issue


@item_router.post("/flag-invalid")
def flag_invalid_review_units(
    review_service: FromDishka[ReviewService],
    logger: Logger,
    dataset_uid: UUID = Query(..., alias="datasetUid"),
    batch_uid: UUID | None = Query(None, alias="batchUid"),
) -> None:
    """Flag every review unit that holds something invalid.

    Asked for rather than done on import: an application that imports metadata
    first and images after has items that are not valid yet until the second
    pass, and only the application knows when that is.
    """
    logger.debug(f"Flag invalid review units in dataset {dataset_uid}.")
    flagged = review_service.flag_invalid_review_units(dataset_uid, batch_uid)
    logger.debug(f"Flagged {flagged} review units for review.")


@item_router.post("/selection-trees")
def get_selection_trees(
    request: SelectionTreeRequest,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> list[SelectionTree]:
    """What selecting or deselecting items together could change with them, as
    a tree above and a tree below each, every node saying whether the schema
    would have it change. Nothing is changed.
    """
    logger.debug(f"Selection trees for {len(request.item_uids)} items.")
    try:
        trees = item_service.selection_trees(request.item_uids, request.select)
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if trees is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="An item was not found"
        )
    return trees


@item_router.post("/select")
def select_items(
    value: ItemBulkSelect,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> ItemSelectResult:
    """Select or deselect items together with exactly the other items chosen
    for them from their selection trees. With ``dryRun`` set, nothing is
    changed and the response says what would be.
    """
    logger.debug(f"Select {len(value.item_uids)} items.")
    try:
        result = item_service.select_many(value)
    except NotAllowedActionError as exception:
        logger.info(f"Refused to change selection: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if result is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail="An item was not found"
        )
    return result


@item_router.post("/item/{item_uid}/select")
def select_item(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    value: ItemSelect,
    logger: Logger,
) -> ItemSelectResult:
    """Select or de-select item, with what follows it as far as the request
    lets the cascade reach. With ``dryRun`` set, nothing is changed and the
    response says what would be.

    Parameters
    ----------
    item_uid: UUID
        ID of item to select
    value: ItemSelect
        Whether to select or deselect, and how far the cascade may reach.

    """
    logger.debug(f"Select item {item_uid}.")
    try:
        result = item_service.select(item_uid, value)
    except NotAllowedActionError as exception:
        logger.info(f"Refused to change selection of {item_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if result is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return result


@item_router.post("/item/{item_uid}")
def save_item(
    item_uid: UUID,
    item: AnyItem,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> AnyItem:
    """Update item with specified id.

    Parameters
    ----------
    item_uid: UUID
        ID of item to update
    item: AnyItem
        Item data to update

    Returns
    ----------
    Item
        Updated item
    """
    logger.debug(f"Save item {item_uid}.")
    if item.uid != item_uid:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f"Item uid {item.uid} does not match path uid {item_uid}",
        )
    updated_item = item_service.update(item)
    if updated_item is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return updated_item


@item_router.post("/add")
def add_item(
    item: AnyItem,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> AnyItem:
    """Add item to project. FastAPI validates ``item`` against the
    discriminated ``AnyItem`` union — invalid payloads surface as 422.
    """
    logger.debug("Add item.")
    try:
        return item_service.add(item)
    except NotAllowedActionError as exception:
        logger.info(f"Refused to add item {item.identifier}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception


@item_router.post("/create")
def create_item(
    item_service: FromDishka[ItemService],
    logger: Logger,
    schema_uid: UUID = Query(..., alias="schemaUid"),
    batch_uid: UUID = Query(..., alias="batchUid"),
    target_parent_uids: Sequence[UUID] | None = Query(None, alias="targetParentUids"),
    identifier: str | None = Query(None),
) -> AnyItem:
    """Create an item in the given batch.

    Parameters
    ----------
    schema_uid: UUID
        Schema UID for the new item.
    batch_uid: UUID
        Batch the new item belongs to. Dataset and project are derived.
    target_parent_uids: Sequence[UUID] | None
        Existing items to attach the new item to as a child.
    identifier: str | None
        Identifier to assign. Falls back to the configured
        ``ItemNamingFactoryInterface`` when not provided.
    """
    logger.debug("Create item.")
    try:
        item = item_service.create(
            schema_uid,
            batch_uid,
            target_parent_uids=target_parent_uids,
            identifier=identifier,
        )
    except NotAllowedActionError as exception:
        logger.info(f"Refused to create item in batch {batch_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if item is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail="Failed to create item",
        )
    return item


@item_router.post("/item/{item_uid}/copy")
def copy_item(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
    target_parent_uids: Sequence[UUID] | None = Query(None, alias="targetParentUids"),
    identifier: str | None = Query(None),
) -> AnyItem:
    """Copy an item.

    Parameters
    ----------
    item_uid: UUID
        ID of item to copy.
    target_parent_uids: Sequence[UUID] | None
        Existing items to attach the copy to as a child.
    identifier: str | None
        Identifier for the copy. Falls back to ``<original> (copy)`` when
        not provided.
    """
    logger.debug(f"Copy item {item_uid} target_parents={target_parent_uids}.")
    try:
        copied_item = item_service.copy(
            item_uid,
            target_parent_uids=target_parent_uids,
            identifier=identifier,
        )
    except NotAllowedActionError as exception:
        logger.info(f"Refused to copy item {item_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    if copied_item is None:
        logger.error(f"Item {item_uid} not found.")
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return copied_item


@item_router.get("")
@item_router.post("")
def get_items_get(
    item_service: FromDishka[ItemService],
    table_request: TableRequest | None = None,
    dataset_uid: UUID = Query(..., alias="datasetUid"),
    item_schema_uid: UUID = Query(..., alias="itemSchemaUid"),
    batch_uid: UUID | None = Query(None, alias="batchUid"),
) -> ItemsResponse:
    """Get items of specified type from dataset (GET method).

    Parameters
    ----------
    dataset_uid: UUID
        ID of dataset to get items from
    item_schema_uid: UUID
        Item schema to get
    batch_uid: UUID | None
        Optional batch UID filter

    Returns
    ----------
    ItemsResponse
        Items and count
    """
    table_request = table_request or TableRequest()

    items = item_service.get_for_schema(
        item_schema_uid,
        dataset_uid,
        batch_uid,
        table_request.start,
        table_request.size,
        table_request.identifier_filter,
        table_request.pseudonym_mode,
        table_request.attribute_filters,
        table_request.relation_filters,
        table_request.tag_filter,
        table_request.sorting,
        table_request.included,
        table_request.validity,
        status_filter=table_request.status_filter,
        uids=table_request.uids,
    )
    count = item_service.get_count_for_schema(
        item_schema_uid,
        dataset_uid,
        batch_uid,
        table_request.identifier_filter,
        table_request.pseudonym_mode,
        table_request.attribute_filters,
        table_request.relation_filters,
        table_request.tag_filter,
        table_request.included,
        table_request.validity,
        status_filter=table_request.status_filter,
        uids=table_request.uids,
    )
    return ItemsResponse(items=list(items), count=count)


@item_router.get("/identities")
def get_identities(
    item_service: FromDishka[ItemService],
    logger: Logger,
    dataset_uid: UUID = Query(..., alias="datasetUid"),
    item_schema_uid: UUID = Query(..., alias="itemSchemaUid"),
    batch_uid: UUID | None = Query(None, alias="batchUid"),
) -> ItemIdentitiesResponse:
    """Get item identities for schema, keyed by UID."""
    logger.debug(f"Get items of schema {item_schema_uid}.")
    items = item_service.get_identities_for_schema(
        item_schema_uid, dataset_uid, batch_uid
    )
    return ItemIdentitiesResponse(identities={str(item.uid): item for item in items})


@item_router.get("/review-queue")
def get_review_queue(
    review_service: FromDishka[ReviewService],
    logger: Logger,
    dataset_uid: UUID = Query(..., alias="datasetUid"),
    item_schema_uid: UUID = Query(..., alias="itemSchemaUid"),
    batch_uid: UUID | None = Query(None, alias="batchUid"),
    review_status: ReviewStatus | None = Query(None, alias="reviewStatus"),
) -> ReviewQueueResponse:
    """Get the items of a schema a reviewer works through, and where they stand.

    Without a status this is every item of the schema, so that something
    nothing flagged can still be picked out and looked at.
    """
    logger.debug(f"Get review queue for schema {item_schema_uid}.")
    return ReviewQueueResponse(
        items=review_service.get_review_queue(
            item_schema_uid, dataset_uid, batch_uid, review_status
        )
    )


@item_router.get("/item/{item_uid}/hierarchy/{hierarchy_layout_uid}")
def get_hierarchy(
    item_uid: UUID,
    hierarchy_layout_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> HierarchyNode:
    """Get what hangs under an item, as the layout asks for it."""
    logger.debug(f"Get hierarchy under item {item_uid}.")
    hierarchy = item_service.get_hierarchy(item_uid, hierarchy_layout_uid)
    if hierarchy is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return hierarchy


@item_router.get("/item/{item_uid}/neighbours")
def get_item_neighbours(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
    batch_uid: UUID | None = Query(None, alias="batchUid"),
    pseudonym_mode: bool = Query(False, alias="pseudonymMode"),
) -> ItemNeighbours:
    """What comes before and after an item among those of its own kind.

    Without a batch this is across the dataset, so that an item opened from a
    view of the whole project is stepped through on the same terms.
    """
    logger.debug(f"Get neighbours of item {item_uid}.")
    return item_service.get_neighbours(item_uid, batch_uid, pseudonym_mode)


@item_router.get("/item/{item_uid}/suggested-child-identifier")
def get_suggested_child_identifier(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
    item_schema_uid: UUID = Query(..., alias="itemSchemaUid"),
) -> NewChildSuggestion:
    """What adding an item of this schema under this one would do."""
    logger.debug(f"Suggest child of schema {item_schema_uid} under {item_uid}.")
    return item_service.suggest_child(item_schema_uid, item_uid)


@item_router.get("/item/{item_uid}/images")
def get_images_for_item(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
    group_by_schema_uid: UUID | None = Query(None, alias="groupBySchemaUid"),
    images_layout_uid: UUID | None = Query(None, alias="imagesLayoutUid"),
) -> Iterable[ImageGroup]:
    """Get the images under an item, as the layout asks for them.

    A layout says what to gather them by and what to show beside them. The
    grouping may be given as well, and then it is what the reader picked in the
    gallery rather than what the layout says — the attributes come along
    either way. Without a layout the grouping has to be given.
    """
    logger.debug(f"Get images for item {item_uid} with layout {images_layout_uid}.")
    if group_by_schema_uid is None and images_layout_uid is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Images can only be gathered by a schema or a layout",
        )
    return item_service.get_images_for_item(
        item_uid, group_by_schema_uid, images_layout_uid
    )


@item_router.get("/item/{item_uid}/overview/{overview_layout_uid}")
@item_router.post("/item/{item_uid}/overview/{overview_layout_uid}")
def get_overview_data(
    item_uid: UUID,
    overview_layout_uid: UUID,
    overview_service: FromDishka[OverviewService],
    item_service: FromDishka[ItemService],
    logger: Logger,
    table_request: TableRequest | None = None,
    pseudonym_mode: bool = Query(False, alias="pseudonymMode"),
    batch_uid: UUID | None = Query(None, alias="batchUid"),
) -> OverviewRoot:
    """Get overview data for an item using the specified overview layout.

    POST with a ``TableRequest`` body to drive previous/next neighbour
    selection from the curate item table's active sort and filters. GET
    (no body) falls back to identifier-ordered, selected-only siblings.
    """
    logger.debug(f"Get overview for item {item_uid} with layout {overview_layout_uid}.")
    try:
        data = overview_service.get_overview_data(
            item_uid,
            overview_layout_uid,
            pseudonym_mode,
            batch_uid,
            table_request,
        )
    except ValueError as exception:
        logger.error(f"Invalid overview request for item {item_uid}", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Invalid overview request",
        ) from exception
    if data is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"Item {item_uid} not found",
        )
    return data


@item_router.post("/item/{item_uid}/move")
def move_item(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    logger: Logger,
    target_parent_uid: UUID = Query(..., alias="targetParentUid"),
) -> AnyItem:
    """Move an item to another parent, keeping the item and everything on it.

    Parameters
    ----------
    item_uid: UUID
        ID of the item to move.
    target_parent_uid: UUID
        Parent to move it to.
    """
    logger.debug(f"Move item {item_uid} to parent {target_parent_uid}.")
    try:
        return item_service.move_to_parent(item_uid, target_parent_uid)
    except ValueError as exception:
        logger.error(f"Cannot move item {item_uid}.", exc_info=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=str(exception),
        ) from exception


@item_router.post("/item/{image_uid}/sample-for-image")
def create_sample_for_image(
    image_uid: UUID,
    request: SampleForImageRequest,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> AnyItem:
    """Make a sample for a parked image and move the image onto it.

    What sample, and under what, is the layout's, see `SampleForImageLayout`.
    Refused with 409 where the image is not parked, its batch is locked, the
    layout makes no sample for it, or the identifier is taken; with 400 where
    the parent is not one the sample can be made under.
    """
    logger.debug(f"Make a sample for image {image_uid} under {request.parent_uid}.")
    try:
        return item_service.create_sample_for_image(
            image_uid,
            request.hierarchy_layout_uid,
            request.parent_uid,
            identifier=request.identifier,
            mappable_values=request.mappable_values,
        )
    except NotAllowedActionError as exception:
        logger.info(f"Refused to make a sample for image {image_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    except ValueError as exception:
        logger.info(f"Cannot make a sample for image {image_uid}: {exception}.")
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail=str(exception)
        ) from exception


@item_router.post("/move-attribute")
def move_attribute(
    request: MoveAttributeRequest,
    item_service: FromDishka[ItemService],
    logger: Logger,
) -> None:
    """Move an attribute value to a place on an existing item, the same one or
    another, swapping it with the value there where there is one."""
    source_path, target_path = request.paths
    logger.debug(
        f"Moving attribute {source_path} from item {request.source_item_uid} to "
        f"{target_path} of {request.target_item_uid}"
    )
    try:
        item_service.move_attribute_value(
            request.source_item_uid,
            source_path,
            request.target_item_uid,
            target_path,
        )
    except ValueError as exception:
        logger.error(
            f"Invalid move-attribute request from item {request.source_item_uid}",
            exc_info=True,
        )
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Invalid move-attribute request",
        ) from exception


@item_router.post("/retry")
def retry(
    image_uids: list[UUID],
    image_pipeline_service: FromDishka[ImagePipelineService],
    logger: Logger,
) -> None:
    """Retry processing for failed or stuck images.

    Every image is checked before any is retried, so that a refusal (409, or
    404 for an image that does not exist) leaves all of them as they were.

    Parameters
    ----------
    image_uids: list[UUID]
        List of image UIDs to retry
    """
    logger.debug(f"Retry images {image_uids}.")
    try:
        image_pipeline_service.assert_can_retry(image_uids)
    except NotAllowedActionError as exception:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT, detail=str(exception)
        ) from exception
    for image_uid in image_uids:
        try:
            image_pipeline_service.retry(image_uid)
        except NotAllowedActionError as exception:
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT, detail=str(exception)
            ) from exception


@item_router.post("/item/{item_uid}/remap")
def remap_item_attributes(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    mapper_service: FromDishka[MapperService],
    logger: Logger,
) -> None:
    """Re-apply the project's mappers to one item's attributes."""
    logger.info(f"Remap item {item_uid}.")
    if item_service.get_optional(item_uid) is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=f"Item {item_uid} not found"
        )
    mapper_service.remap_item(item_uid)


@item_router.post("/item/{item_uid}/remap_hierarchy")
def remap_item_hierarchy_attributes(
    item_uid: UUID,
    item_service: FromDishka[ItemService],
    mapper_service: FromDishka[MapperService],
    logger: Logger,
) -> None:
    """Re-apply mappers to the item and all of its descendants."""
    logger.info(f"Remap item hierarchy rooted at {item_uid}.")
    if item_service.get_optional(item_uid) is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail=f"Item {item_uid} not found"
        )
    mapper_service.remap_item_hierarchy(item_uid)
