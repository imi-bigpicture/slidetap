# SlideTap changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Item grouping: `ItemGroupingPolicy` (`RootSchema.item_grouping`) with `minimum_count` and an optional `close_count`, worked out by the `ItemGrouper` that `SchemaInterface.item_grouper_of()` gives for the root. `ItemGroupingService` and `GET /api/projects/project/{uid}/groups` (optional `batchUid`) give the groups smallest first, marking those too small and listing items in no group. The client shows them in a project and a batch section, as a list and a grid. Groups that are too small can be removed, tagging their items "Group too small". `TableRequest.uids` and the `uids` and `compact` props of `ItemTable` limit a table to given items.
- `POST /api/items/move-attribute` takes `sourcePath` and `targetPath`, such as `["statement", "diagnoses", 2]`, instead of `attributeTag`. The value is swapped with the one at the target, or moved there if there is none, such as past the end of a list. Both paths must lead to the same attribute schema in the same kind of holder (`SchemaService.assert_paths_hold_same_kind()`). `AttributePath` reads and replaces values inside an attribute. In the overview, list entries get drag handles to swap or move them within and between items.
- `ListAttributeSchema.unique_items`: a list with two equal entries is not valid. Codes are compared by scheme and code, text trimmed, measurements by value and unit, and unmapped values by their text. The client marks repeats and does not offer codes the list already has.
- The client edits a list of codes as one row per code, each with the usual code lookup and mapping field. A list shows its description above its entries.
- `SLIDETAP_DOWNLOAD` and `SLIDETAP_PROCESSING` set the download and processing folders apart from `SLIDETAP_STORAGE`. Unset, they are subfolders of it, as before.
- `ImageImportInterface.pre_processes_separately`, True by default. When False, a batch goes from search straight to post-processing, and each image is downloaded and pre-processed in its post-processing task. Retries resume where they stopped, and a converted image's download is removed. `ApplicationPolicy` and `GET /api/application/policy` tell the client, which then hides the pre-processing step.
- `ImageViewInterface`, given to `WebAppProvider` as `image_view_interface`, reads images for viewing. The default, `FileImageViewInterface`, reads the downloaded files. It is given an `ImageToView`, kept for `image_cache.image_seconds` (5 by default). A moved image is opened from where it now is, and one whose files are gone gives not found.
- `slidetap-db snapshot create`, `list`, `restore` and `prune` take and restore snapshots of the database, kept in `SLIDETAP_SNAPSHOTS` or else in the `snapshots` folder of `SLIDETAP_STORAGE`. A Postgres database needs the Postgres client tools of the server's version. A restore is refused while other sessions are connected, unless `--force` ends them, and takes a snapshot of what it replaces first.
- A `slidetap` command holding the command groups of SlideTap, `slidetap db` and `slidetap mappers`, and those of the installed applications, which an application adds as a `typer.Typer` in the `slidetap.cli` entry point group. A group that cannot be loaded is left out with a warning. A command exits with 0 when done, 1 when it failed, 2 on a usage error and 3 when SlideTap refused it. `slidetap-db` and `slidetap-mappers` still work.
- For writing commands, `slidetap.cli.change.change()` runs a change in one transaction, rolled back unless `--apply` is given, and takes a snapshot of the database first when it is applied. `slidetap.cli.context.ApplicationContainer` opens the container of the application named by `SLIDETAP_TASK_APP`, with the task queue open for a command that queues work. That needs a `create_container()` that takes further providers, as the example application's does.
- `slidetap project list` and `show`, `slidetap batch list` and `show`, and `slidetap item show` print what is stored, and `slidetap task summary` and `task list` what the background queue holds. `batch show` counts the items of each schema in the batch, and the images by status. Each takes `--json`, printing the field names of the web API. A uid that is not found fails with exit code 1. The `task` commands open the task queue, so the application's `create_container()` must take further providers.
- `slidetap project create`, `complete`, `export` and `delete`, and `slidetap batch create`, `search`, `pre-process`, `process`, `lock`, `reopen`, `store`, `export` and `delete` take a project or a batch through its steps as the web app does, and print it as the step left it. A step that runs in the background is queued and the command returns at once. `batch search` takes the file of search criteria with its content type given by its extension, or by `--content-type`. Deleting, and searching a batch that has been searched, need `--yes`. All but `batch create`, `lock` and `reopen` open the task queue. A file the importer cannot read, or something that is gone, fails with exit code 1.
- The commands that queue work take `--wait`, to wait until it is done, and `--timeout` seconds. A batch, or for a project any of its batches, that ends failed, or an image of it that failed, fails the command with exit code 1. A wait that times out exits with 4 and one stopped with Ctrl-C with 130, the work going on in the background.
- `slidetap batch remap` and `slidetap project remap` apply the project's mappers again, as Remap on a batch in the web app does: only to a batch that is searched, pre-processed or processed, in a project that can be changed. `project remap` queues each batch of the project that can be remapped and lists the others as skipped. With `--wait`, they wait on the task queue, as a remap leaves the batch status as it was, and fail if a remap failed.
- `slidetap project migration start`, `show`, `submit` and `revert` migrate a project as the web app does, refused where it refuses. `resolve --empty` leaves an attribute of an issue empty or accepts it as dropped; an issue is resolved with a value in the web app. `start --wait` waits until the migration is planned, and `submit --wait` until it is completed.
- `slidetap mappers stale` lists the stored mapping items whose expressions the application's mappers no longer give, from `MapperService.get_stale_mapping_items()`. Nothing is removed, as a mapping made by hand for one of these mappers is listed too.
- `Scheduler.remapping_is_queued()` and `remapping_failed()` tell whether a remap of a batch is waiting or running, and whether the latest one failed.
- `OrchestrationProvider` gives the scheduler and the orchestration services to a container without `WebAppProvider`.
- `slidetap task pause <queue>` pauses a queue until `task resume <queue>`, or for `--for` (such as `2h`) or `--until` (such as `18:00`): its workers take no new jobs and let those they run finish, and the jobs waiting stay as they are. `task pauses` lists the pauses, with who paused and why. The pauses are kept in the new `queue_pause` table, through `QueuePauseService`, and a pause with an end is over once it has passed by the database's clock.
- `slidetap task prioritize --queue/--task/--project/--batch` with `--raise`, `--lower`, `--to N` or `--reset` changes the priority of the jobs waiting, such as to have one batch done before another. Without `--apply` it counts what would change. The jobs keep their place, attempts and locks, and jobs queued later have the priority of their task. `TaskControlService` does both, and `JobScopeService` finds the project and batch of a job.
- `task.queue_concurrency` in `config.yaml` sets how many jobs of each queue a worker process runs in parallel, and `task.pause_poll_interval` how often, in seconds, it looks for queues paused or resumed (10 by default).

### Changed

- `slidetap-task-worker` runs a worker for each queue, each with slots of its own, instead of one worker for all queues. `task.concurrency` is now the number of image processing jobs run in parallel. Each worker process stores images to the outbox one at a time, and runs metadata imports and the jobs of the `default` queue two at a time, unless `task.queue_concurrency` says otherwise. A queue an application's own tasks are in gets a worker too, as does Procrastinate's `builtin` queue.
- Storing images to the outbox has its own queue, `image_storing`, apart from `image_processing`, so that it can be paused and sized apart. The migration moves the storing jobs waiting there. A worker started some other way than `slidetap-task-worker`, with the queues it takes given, must be given `image_storing` too.
- Completing, exporting and deleting a project, and deleting a batch, are done by `ImagePipelineService.complete_project`, `MetadataExportService.export_project` and the new `DeletionService`, rather than in the routers. A project that is not completed is refused with `ProjectNotCompletedError`, and one with items missing a pseudonym with `MissingPseudonymsError`, both still answered with 400. Completing an unknown project now gives 404 rather than 500.
- Remapping a batch is checked and queued by the new `RemapService.remap_batch`, and starting and submitting a migration by the new `SchemaMigrationService`, which reverts the migration, or sets it back to being curated, if its task cannot be queued, rather than in the routers. A batch remap refused for its status says which statuses are remapped. `REMAPPABLE_BATCH_STATUSES` names the statuses a batch can be remapped in.
- `ImagePipelineService`, `MetadataImportService`, `MetadataExportService` and `TaskQueueService` are in `slidetap.orchestration`, as the `slidetap` command uses them too. `slidetap.web.services` still gives them.
- Requires wsidicomizer 0.33, wsidicom 0.38 and opentile 0.28, so libturbojpeg no longer needs to be installed.
- Replacing a project's identifiers with pseudonyms also clears every item's external identifier. An image that is not converted can then no longer be viewed or downloaded from its source.

### Fixed

- A project whose export fails or is refused keeps the reason as `status_message`, which the Export page shows, as a batch does.
- A batch whose images are pre-processed during post-processing can be started: its validation no longer counts image attributes that only processing reads.
- A batch with an image that failed to download finishes post-processing once its other images are done.
- The thumbnail of an image that failed to be stored is made from its converted files.
- Drag handles show their own hand cursor, visible on both themes.
- Codes two levels down, such as in a list inside an object, are mapped.
- A mapping expression longer than 128 characters is stored. `mapping_item.expression` and `literal` are text, with a migration.
- Editing one attribute in an object attribute keeps what was mapped of the others. The edit used to start from the imported value, so the other attributes showed unmapped from then on.
- Storing moves a converted image whose metadata has not changed, instead of writing it again. Its digest is now taken the same way at conversion as at storing.
- Locking a batch is refused while a selected sample lacks a parent its schema requires, such as a slide with no block. This is read from the links themselves, so a sample still marked valid after losing its parent is caught.
- Resuming storing of a batch stores its images that failed to store again, without retrying each first. Resume storing is offered whenever no store of the batch is queued or running, also when images were set back by hand.

## [0.4.0-rc.1] - 2026-10-26

### Breaking changes

- `SchemaInterface.create()` is replaced by `root()`, the root of new projects, and `previous_roots()` gives the roots of earlier versions.
- `SchemaService` takes the plugin's `SchemaInterface`, which it asks for its roots, and the `DatabaseService`.
- `SchemaService` no longer has the members of a single root, such as `root`, `get_root()` without a uid, `items`, and the layout lookups: use `default_root` or the root of the project.
- `ValidationService.pending_expression()` and `ReviewService.review_unit_uids_in()` take the root the item schemas are in.
- `SchemaService.attributes`, `private_attributes`, and `get_attributes()` are removed: use `get_attribute()`, `get_private_attribute()`, `get_any_attribute()`, or the lookups of a root.
- `NotAllowedActionError` and `NotFoundError` are imported from `slidetap.model`, as `slidetap.database` no longer exports them.
- `ImagePipelineService` no longer takes a `RootSchema`.
- `ProjectService.get_all_of_root_schema()` is removed, and `get_all(root_schema_uid)` replaces it.
- `DatabaseService.get_mapper_by_name()` takes the family of the mapper.
- `MetadataExportService` takes a `SchemaService`.
- `MetadataImportService.create_project(name)` creates the project with its dataset and default batch, and `create_dataset()` is removed.
- The projects on a previous root are view only: only those on the root of new projects can be changed.
- `SchemaInterface.get_schema_type()` and the injected root schema of new projects are removed: a plugin reads the root from the `SchemaService`.
- Neither the web app nor a worker starts while projects in the database are on a root schema that is not provided, and the error names those roots.
- Neither the web app nor a worker starts while projects hold items or attributes on schemas their root does not have, and the error names those roots.
- The stored mappers are set up on deploy by `slidetap-mappers set-up`, not at startup of the web app, so the plugin's mapper sheets are injected only when it runs.
- `ItemService.get_hierarchy()`, `ItemService.get_images_for_item()`, and `OverviewService.get_overview_data()` take the uid of the layout, which they look up in the root of the item.
- `BatchService` takes a `VerificationService`.
- `GET /api/images/thumbnails/{dataset_uid}` and `ImageService.get_images_with_thumbnail()` are removed.

### Added

- `MetadataExportInterface.export_notices()`, what a curator should know about how an item is exported where it is exported otherwise than stored, as `ExportNotice`s of an `ExportNoticeKind` such as a case exported as several, and `GET /api/items/item/{item_uid}/export-notices`. The client shows them at the top of the item details and above the preview in the `export_preview` review panel.
- The DICOM files of an image are named `0.dcm`, `1.dcm` and so on, in the order they are written, both at post-processing and when they are written again on storing, instead of after their SOP instance uid. The name is kept on the image, and a uid kept there would link every exported file back to the image whatever else of the link is cut.
- Batch verification: a `VerificationPolicy` on the review unit of a root has review units drawn at random from a batch and passed or failed by hand on the Verify page. The Validate page is removed, and Verify is offered only for projects whose root declares a policy. A failed unit raises a review issue of the new `VERIFICATION` source, and blocks completing the batch until it passes again or is taken out of the project. Where the policy requires it, a batch is also completed only once at least the policy's minimum of units still in the project have been drawn, and every one of them decided on and not changed since. Each round records the seed it was drawn with, always picked at random by the server so that a draw cannot be steered, and the population it was drawn from. The draw dialog says why the policy suggests the size it does, and what completing the batch requires. Nothing can be edited on the Verify page: what is wrong is failed with a reason and fixed in review.
- Items record when what they hold, or anything under them, last changed, kept on every flush whichever way the change was made.
- An `export_preview` review panel, showing what the metadata export writes for a unit and everything connected to it, one tab per file, from the new `MetadataExportInterface.preview_export()` and `GET /api/items/item/{item_uid}/export-preview`. An interface that does not implement it previews the unit alone.

- `DELETING` batch and project statuses, shown while a background task removes what they hold.
- Deleting a batch asks for confirmation in the client and removes the downloaded and processed files of its images.
- Export is refused, with the reason, for a project with a batch being deleted or a selected image that was never stored.
- `SchemaInterface.previous_roots()` lets a plugin provide the roots of earlier versions that projects are still on, as view only.
- A project on a view-only root can be viewed, validated, and deleted, and every change to it is refused with 409.
- Root schemas have an optional `version` and a `family_uid`, and are shown by name and version.
- Schema endpoints `/schemas/roots` and `/schemas/root/{uid}`, and a `rootSchemaUid` parameter for what is looked up within a root.
- Endpoint `/projects/project/{uid}/actions` saying what a project can be offered.
- `SchemaService.change_refusal` and `assert_can_change` decide whether a project can be changed from its root and its state, and a deleted project is refused as its actions say.
- Mappers stored without a family are given it by `slidetap-mappers set-up`, and one whose attribute no provided root has is adopted by name.
- `SchemaInterface.migration_from(root)` lets a plugin provide a `SchemaMigration` moving the projects on a previous root to the root of new projects.
- `slidetap-mappers set-up` sets up the stored mappers with the container from `create_container()` in the `container` module of the package named by `SLIDETAP_TASK_APP`.
- A `SchemaMigration` names the item schemas it migrates, and only their items are read and rewritten; every other item schema must be the same in the target root, checked at startup.
- A migration returns None for a project, dataset, or item that is the same on the target root, which is left untouched, refused at planning where its schema changed.
- A migrating project status, while which nothing can be changed in the project and it cannot be deleted (database migration).
- Projects record when they were last exported, and a project that was exported is never migrated (database migration).
- A project is not migrated while work is under way in a batch, or once its images are stored or locked in a batch to be.
- A mapper of an attribute a migration gives another schema is moved to that schema by `MapperMigrationService.migrate_mappers()`, before the mappers of the plugin are injected.
- A mapper moved by a migration is given the family of the root of new projects, and the set-up fails where that family has another mapper of its name.
- A migrated project returns to the status it had before the migration.
- A migration gives every search item of a project its item schema on the root migrated to.
- `SchemaMigration.migrate_item_schema()` gives the item schema of the target root that an item schema of the source migrates to.
- A project is migrated in steps, with what the migration could not convert resolved by a curator before it is completed (database migration).
- `EntityMigrationResult` in `slidetap.model`, what a migration returns for a project, dataset, or item, holds an `UnresolvedAttributeMigration` at the tag of each attribute the migration could not convert, for the curator to resolve.
- Planning a migration also makes an attribute issue of every top-level attribute the migration leaves invalid that was valid before.
- An attribute with a value that a migration drops is an attribute issue, which the curator accepts before the migration can be submitted.
- A resolved value keeps the row, lock, and read-only flag of the attribute it resolves.
- Endpoints for the steps of migrating a project.
- The actions of a project say whether its root has a migration, and why the project cannot be migrated.
- A Convert view in the client, listed only where a root has a migration, that starts a conversion and goes through what it could not convert, item by item.
- Planning and completing a migration write how far they have come, the step and how many of its entities are done, and the Convert view shows it as a progress bar.
- A migration is planned and completed in chunks of 2000 items, each loaded with everything the planning reads, and completing validates again only the items the migration changed, with the other side of their relations.
- A `NotFoundError` raised by a service is answered with 404 on every endpoint.
- `ProjectService.get_completed()` and `get_exportable()` give a project where it is completed, or can be exported.
- A `SampleForImageLayout` on a hierarchy level of images, `sample_for_image`, lets a curator make a sample for a parked image by dropping it on an item of the sample's parent schema in the tree, such as a slide for a scan LIS has no slide for, dropped on its block. The client asks for the identifier, the image's own by default, and the values the layout fills from the image's attributes, which the sample is given as mappable values. `ItemService.create_sample_for_image()` and `POST /api/items/item/{image_uid}/sample-for-image` make the sample in the image's batch and move the image onto it in one step, refusing with 409 an image that is not parked or an identifier that is taken, and with 400 a parent outside the item the image is parked on.
- `ItemService.create()` takes a `name` and the `mappable_values` of the new item.
- `Attribute.effective_layer` says which value of an attribute is in effect, as an `AttributeValueLayer`, and `values_below_effective` which values are below it.

### Changed

- The batch's Complete page is the Lock page, as what it does is lock a curated batch; "completed" is kept for a batch whose images are in the outbox. The Export page stores the images of the locked batches to the outbox (`POST /api/projects/project/{uid}/complete`), which the client never called, and offers submitting only once every batch is stored, showing for each batch how many of its images are stored and how many failed, from the new `GET /api/batches/batch/{uid}/storing`.
- Batch and project deletion run as background tasks. `DELETE /api/batches/batch/{uid}` and `DELETE /api/projects/project/{uid}` mark the row as deleting, answer `{"status": "scheduled"}` and refuse with `409` while a worker holds the batch.
- A batch that is locked, storing images or completed can no longer be deleted; a locked batch is reopened first.
- Items in a batch are deleted with set-based statements instead of one at a time.
- Flagging the review units holding something invalid loads what is under 500 units at a time, instead of an item at a time as it walks down.
- `BatchStatus.DELETED` is now `13` and `ProjectStatus.DELETED` is `12` on the wire; client and server are deployed together.
- `BaseProvider` takes any factory of the `SchemaInterface`, not only its class.
- Every operation on a project reads its item schemas from the root schema the project was created with.
- The project list shows the projects of every root, and the root each is on.
- Mappers are unique by name within a family of root schemas (database migration).
- Injecting a mapping again with another attribute updates the mapping and the values it was applied to, so the injected sheet wins. Only the attributes the changed mappings of a mapper mapped are read, and they are mapped again in one pass once the sheet is stored, without counting as hits again.
- Mapping from the mapping items held for an import looks a value up by an index of the items, instead of reading through every item of the mapper.
- A changed or deleted mapping leaves what it mapped in projects that cannot be changed or were exported.
- Requires pydantic 2.10 or later.
- A root schema provided more than once is refused.
- The client shows a project with its own root schema and disables the actions the project cannot be offered.
- The Schemas page of the client shows the root schema chosen among those provided, by default the root of new projects.

### Fixed

- Storing an image whose metadata changed no longer fails where the storage folder is configured without a drive on Windows, such as `/mnt/c/...`.
- Deleting a large batch no longer blocks the web server for the duration of the delete.
- A batch delete that is interrupted no longer leaves a deleted batch behind with its items still selected in the dataset.

## [0.3.0] - 2026-09-11

### Added

- Review workflow where items and attributes can be flagged, rejected and re-evaluated, with a review view listing all outstanding issues.
- Hierarchy and overview views for curating items, including moving attributes between items and creating or deleting items.
- Pseudonym support through `PseudonymFactoryInterface`, with display modes and options to change or clear pseudonyms.
- Item naming through `ItemNamingFactoryInterface`.
- Private attributes, and tags and comments on items.
- Alembic migrations with a `slidetap-db` console script for managing the database schema.
- Health endpoint for readiness checks.
- Logging configured from a `logging:` section in the YAML config using `dictConfig`.
- PHI is removed from DICOM input files during image processing.
- Images are stored to an outbox as a tracked image status, so that a lost storage mount can be retried instead of failing the batch.
- Item identifiers are enforced unique per schema and dataset in the database.
- Light and dark theme in the client.
- The WSI viewer can display groups of images.
- Extension points for custom frontend components and additional API routes.

### Changed

- Web backend migrated from Flask to FastAPI, using Pydantic models instead of marshmallow and Dishka for dependency injection.
- Background task queue migrated from Celery to Procrastinate. Workers are run via the `slidetap-task-worker` console script; the task queue uses Postgres directly (`SLIDETAP_DBURI`), no broker required.
- Minimum supported Python raised to 3.12.
- Database driver changed from psycopg2 to psycopg 3.
- Python packaging moved from Poetry to uv, and the client from npm to pnpm.
- Console scripts rewritten with Typer.
- Client tables rebuilt on TanStack Table with custom components, replacing Material React Table.
- Excel metadata export moved to an optional `xlsx` extra.
- Hard-coded basic auth replaced by a JSON file backed `JsonFileAuthInterface`.
- Linting and formatting handled by ruff, pyright and typos, replacing flake8, black and codespell.

### Fixed

- Storage move and copy failures are no longer swallowed, and the outbox is no longer deleted before the move completes.
- Project deletion no longer fails when the dataset contains item schemas that are unknown to the application.
- Re-import of a batch handles items shared with other batches instead of duplicating them.
- The client stops polling projects and batches that are idle.

## [0.2.0] - 2025-05-27

### Changed

- Cleaner definition of external interfaces that needs to be implemented.
- Storing of nested attributes in serialized form.
- Static schemas.
- Database querying using explicit sessions.

## [0.1.0] - 2024-10-24

### Added

- Initial release of SlideTap

[Unreleased]: https://github.com/imi-bigpicture/slidetap/compare/v0.4.0-rc.1..HEAD
[0.4.0-rc.1]: https://github.com/imi-bigpicture/slidetap/compare/v0.3.0..v0.4.0-rc.1
[0.3.0]: https://github.com/imi-bigpicture/slidetap/tree/refs/tags/v0.3.0
[0.2.0]: https://github.com/imi-bigpicture/slidetap/tree/refs/tags/v0.2.0
[0.1.0]: https://github.com/imi-bigpicture/slidetap/tree/refs/tags/v0.1.0
