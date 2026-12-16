# _SlideTap_ back-end

The _SlideTap_ back-end is responsible for interacting with the database and provide services for handling metadata and images. The front-end communicates with the back-end using REST controllers. The application requires that several user-specific implementations are provided, see [Required implementations](#required-implementations).

## Requirements

The back-end requires Python >=3.12. Other main dependencies are:

- FastAPI for serving controllers.
- Procrastinate for running background tasks.
- SqlAlchemy for database store. Using either sqllite or postgresql is supported.
- Pydantic for serializing items for the front-end.
- WsiDicom and WsiDicomizer for reading WSIs.
- dishka for dependency injection.

## Components

The back-end application is divided into modules:

- Web: Controllers and services for the front-end.
- Task: For running background tasks.
- Database: for storing and retrieving entities.
- Config: Configuration of the application.
- Services: Services for use with web controllers and background tasks.

The application is run as a web application serving the controllers and one or more workers running the background tasks.

## Required implementations

A SlideTap application is built up using various components, some that are generic, some that are specific to the type of dataset to produce, and some that are specific to the user environment. The components that are specific are:

### Schema

A `Schema` defines what kind of `Samples`, `Images`, `Annotations`, and `Observations` that can be created, how they can be related, and what kind of `Attributes` they can have. _SlideTap_ can be configured to use different metadata schemas, but does not come with any defined `Schemas` (except for the example application). A suitable `Schema` must thus be created by the user. A `Schema` is composed a `ProjectSchema`, a `DatasetSchema`, one or more `ItemSchema`s, describing the structure and relation of for example samples and images, and `AttributeSchema`s, describing the structure of attributes assigned to a project and items. See `apps/example/src/slidetap_example/schema.py` for an example of a `Schema`.

#### ItemSchema

A `ItemSchema` can be of four types:

- `SampleSchema`: Describing a sample, such as a patient, specimen, block, or slide, defining how a sample relates to other samples (e.g. sampled from) and what attributes a sample can have (e.g. ´embedding medium´, ´staining´).

- `ImageSchema`: Describing an image, typically a WSI, with what sample types it can image and attributes the image can have.

- `AnnotationSchema`: Describing an annotation done on an image.

- `ObservationSchema`: Describing an observation done on either a sample, an image, or an annotation.

#### AttributeSchema

An attribute schema describes an attribute, and can be of different type depending on the required value type:

- `StringAttributeSchema`: Used for attributes that are represented by a string value.

- `NumericAttributeSchema` Used for attributes that are represented by a integer or float value.

- `MeasurementAttributeSchema` Used for attributes that are represented by a float value and a unit.

- `DatetimeAttributeSchema` Used for attributes that are represented by a time, date, or datetime value.

- `BooleanAttributeSchema` Used for attributes that are represented by a boolean value.

- `CodeAttributeSchema` Used for attributes that are represented by a code (code, scheme, meaning) value.

- `ObjectAttributeSchema` Use for attributes that in itself contain other attributes.

- `ListAttributeSchema` Used for attributes that are a list of attributes.

- `UnionAttributeSchema` Used for attributes that can be of two or more value types.

### Importers and exporters

### MetadataImportInterface

A [`MetadataImportInterface`](https://github.com/imi-bigpicture/slidetap/blob/main/slidetap-app/src/slidetap/external_interfaces/metadata_import.py) is responsible for importing metadata from an outsde source, such as a LIMS, and organize it into the used schema.

### ImageImportInterface

An [`ImageImportInterface`](https://github.com/imi-bigpicture/slidetap/blob/main/slidetap-app/src/slidetap/external_interfaces/image_import.py) is responsible for importing images from an outsde source, such as a PACS, and making it available for further use.

### MetadataExportInterface

A [`MetadataExportInterface`](https://github.com/imi-bigpicture/slidetap/blob/main/slidetap-app/src/slidetap/external_interfaces/metadata_export.py) that can export the curated metadata in a project to a serialized format for storage.

### ImageExportInterface

An [`ImageExportInterface`](https://github.com/imi-bigpicture/slidetap/blob/main/slidetap-app/src/slidetap/external_interfaces/image_export.py) that can export the images in a project to storage in required format.

### Authentication and login

An [`AuthInterface`](https://github.com/imi-bigpicture/slidetap/blob/main/slidetap-app/src/slidetap/external_interfaces/auth.py) that authenticates users.

These components must be created by the user, see [Example application](#example-application)

### Create application

The back-end application is created using the `create()`-method of the [`SlideTapWebAppFactory`](src/slidetap/web/app_factory.py)-class and the [`SlideTapTaskAppFactory`](src/slidetap/task/app_factory.py)-class.

#### Create web application

Create a `web_app_factory.py`-file with a `create_app()`-method that builds a Dishka container from your providers and passes it to `SlideTapWebAppFactory.create()`:

```python
from dishka import make_async_container
from fastapi import FastAPI
from slidetap import BaseProvider
from slidetap.service_provider import ConfigProvider
from slidetap.task import ProcrastinateAppProvider
from slidetap.web import SlideTapWebAppFactory, WebAppProvider


def create_app() -> FastAPI:
    base_provider = BaseProvider(
        schema_interface=YourSchemaInterface,
        metadata_export_interface=YourMetadataExportInterface,
        metadata_import_interface=YourMetadataImportInterface,
        image_import_interface=YourImageImportInterface,
        mapper_injector=YourMapperInjector,
    )
    config_provider = ConfigProvider()
    config_provider.provide(YourConfig.parse, provides=YourConfig)
    web_provider = WebAppProvider(auth_interface=YourAuthInterface)
    app_provider = ProcrastinateAppProvider()
    container = make_async_container(
        base_provider, config_provider, web_provider, app_provider
    )
    return SlideTapWebAppFactory.create(container=container)
```

`ProcrastinateAppProvider` is required because `WebAppProvider` provides the
`Scheduler`, which needs the Procrastinate `App` to defer tasks.

Add any additional dependencies to the relevant provider. A lambda can be used
to provide an already-instanced dependency:

```python
    web_provider.provide(SomeDependency)
    web_provider.provide(lambda: some_instance, provides=SomeInstancedDependency)
```

Next create a `web_app.py` file importing your app factory and creating the app:

```python
from your_web_app_factory import create_app

app = create_app()
```

#### Create a task application

Create a `task_app_factory.py`-file with a `make_task_app()`-method that builds a Dishka container from your providers and passes it to `SlideTapTaskAppFactory.create()`:

```python
from dishka import make_container
from procrastinate import App as TaskApp
from slidetap import BaseProvider
from slidetap.service_provider import ConfigProvider
from slidetap.task import (
    ProcrastinateAppProvider,
    SlideTapTaskAppFactory,
    TaskAppProvider,
)


def make_task_app() -> TaskApp:
    base_provider = BaseProvider(
        schema_interface=YourSchemaInterface,
        metadata_export_interface=YourMetadataExportInterface,
        metadata_import_interface=YourMetadataImportInterface,
        image_import_interface=YourImageImportInterface,
        mapper_injector=YourMapperInjector,
    )
    task_provider = TaskAppProvider(
        image_export_interface=YourImageExportInterface,
    )
    app_provider = ProcrastinateAppProvider()
    config_provider = ConfigProvider()
    container = make_container(
        base_provider, task_provider, app_provider, config_provider
    )
    return SlideTapTaskAppFactory.create(container=container)
```

Add any additional dependencies to the relevant provider.

Next create a `task_app.py` file importing your app factory and creating the app:

```python
from your_task_app_factory import make_task_app

task_app = make_task_app()
```

Workers are run via the `slidetap-task-worker` console script, which runs a
worker for each queue, reads `concurrency`, `queue_concurrency`,
`stalled_worker_timeout` and `pause_poll_interval` from `config.yaml` under the
`task:` section (see [Tasks](../docs/tasks.md)) and uses `SLIDETAP_TASK_APP` to locate the App
module:

```console
> SLIDETAP_TASK_APP=your_package uv run slidetap-task-worker
```

#### Create a container factory

The mappers are set up on deploy by `slidetap-mappers set-up` (see [Setting up
the mappers](#setting-up-the-mappers)), which takes a function returning a
container with your `BaseProvider` and configuration:

```python
from dishka import Container, make_container
from slidetap import BaseProvider
from slidetap.service_provider import ConfigProvider


def create_container() -> Container:
    base_provider = BaseProvider(
        schema_interface=YourSchemaInterface,
        metadata_export_interface=YourMetadataExportInterface,
        metadata_import_interface=YourMetadataImportInterface,
        image_import_interface=YourImageImportInterface,
        mapper_injector=YourMapperInjector,
    )
    return make_container(base_provider, ConfigProvider())
```

The example app builds the providers in `container.py` once, and its web and
task apps add theirs to them.

The `slidetap` commands use the container of `create_container()` in a
`cli_container` module, if the package has one, or else the one above. The
commands that queue work need the task queue in it, which the example app's
`cli_container.py` adds:

```python
from slidetap.cli.context import OpenedTaskAppProvider
from slidetap.orchestration import OrchestrationProvider
from slidetap.task import ProcrastinateAppProvider


def create_container() -> Container:
    return container.create_container(
        ProcrastinateAppProvider(), OrchestrationProvider(), OpenedTaskAppProvider()
    )
```

`OpenedTaskAppProvider` opens the Procrastinate app only for a command that uses
it.

For ad-hoc / debugging runs (custom queues, `--verbose`, …) the
Procrastinate CLI is still available:

```console
> uv run procrastinate --app=your_package.task_app.task_app worker
```

### Example application

A simple example application, located in `apps/example`, is provided for demonstration and testing. It is a separate distribution, `slidetap-example`, installed alongside the library, and it can be run with uvicorn as shown below or made into a docker image. The example application reads metadata from an uploaded json file (see `tests/test_data/input.json`).

See [Setup test data](#setup-test-data) for how to download the needed test images.

## Development

This section assumes that the commands are issued in the `slidetap-app` subfolder.

### Setup

First install uv according to [instructions](https://docs.astral.sh/uv/getting-started/installation/).

### Configuration of application

Configuration is split in two. Secrets and per-deployment paths are read from
the environment, everything else from a YAML file whose location is given by
`SLIDETAP_CONFIG_FILE`. Nothing is parsed at all unless that variable is set.

Create an `.env`-file in the project folder setting the following environment
variables:

- SLIDETAP_CONFIG_FILE: Path to the config.yaml holding the rest of the settings.
- SLIDETAP_SECRET_KEY: The secret key to sign access tokens with, at least 32 bytes long. Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
- SLIDETAP_STORAGE: Path to location where to store data.
- SLIDETAP_DOWNLOAD: Path to download images to before they are converted, if not `download` under `SLIDETAP_STORAGE`. Can be on a local disk; the web app and every worker need to reach the same folder.
- SLIDETAP_PROCESSING: Path to convert images in before they are moved to the outbox, if not `processing` under `SLIDETAP_STORAGE`. Can be on a local disk, as `SLIDETAP_DOWNLOAD`.
- SLIDETAP_DBURI: URI for database storage, which also holds the task queue.
- SLIDETAP_CORS_ORIGINS: Origins the front end is served from, if it is not served from the same origin as the API.
- SLIDETAP_MAPPING_FILE: Path to a mapping file to load, if any.

```env
SLIDETAP_CONFIG_FILE=C:\temp\slidetap\config.yaml
SLIDETAP_SECRET_KEY=a-development-key-of-at-least-32-bytes
SLIDETAP_STORAGE=C:\temp\slidetap
SLIDETAP_DBURI=sqlite:///C:/temp/slidetap/db.sqlite
SLIDETAP_CORS_ORIGINS=http://localhost:13000
```

The YAML file carries the settings that are not secrets:

```yaml
keep_alive: 900
access_token_expiration: 3600
log_level: INFO
restore_projects: false
dicomization:
  levels: all
  threads: 1
task:
  concurrency: 4
  stalled_worker_timeout: 30
```

`access_token_expiration` is how long, in seconds, a user can be idle before
the login expires, and `keep_alive` is how often, in seconds, the client sends
a keep alive while logged in. A keep alive renews the login only if the user
has been active, but always keeps the auth interface session alive. If the auth
interface gives a session a keep alive timeout, the client sends a keep alive
at least three times within that timeout, so the auth interface session lasts
as long as the login.

### To run webserver

```console
> uv run uvicorn slidetap_example.web_app:app --reload --port 5001
```

Substitute your own package for `slidetap_example`. Port 5001 is what the
front-end dev server proxies `/api` to.

### To run a task worker

```console
> SLIDETAP_TASK_APP=slidetap_example uv run slidetap-task-worker
```

### Setup test data

To run the integration test, you need to place two wsi images (for example [CMU-1-SMALL-REGION.SVS](https://cytomine.com/collection/cmu-1/cmu-1-small-region-svs)) in the `tests\test_data\Image 1` and `Image 2` folders, named `Image 1.svs` and `Image 2.svs`.

### To run test

```console
> uv run pytest
```

### Database migrations

The database schema is versioned with Alembic. Migration scripts live in
`src/slidetap/migrations/versions/` and ship with the `slidetap` package.
Migrations are **not** run automatically by the application — they are an
explicit deploy step. The web app and the task worker check the database
revision against the one the code was built for when they start, and refuse
to start with instructions if it is behind, so an un-migrated database fails
the boot rather than each request.

Apply migrations with:

```console
> SLIDETAP_DBURI=postgresql://... uv run slidetap-db upgrade
```

The command builds its Alembic configuration in code (see
`src/slidetap/migrations/cli.py`), so it works from any working directory and
in any deployment that installs `slidetap`, with no `alembic.ini` needed.
`alembic.ini` is for the development commands below, run from `slidetap-app/`.

Make this part of your deploy pipeline. The `example/docker-compose.yml`
stack wires this in as a one-shot `dbmigrate` service that runs
`slidetap-db upgrade` followed by `slidetap-task-init-schema` (which
applies Procrastinate's schema and any pending incremental migrations)
once, and exits. `appservice` and `taskservice` use
`depends_on: { dbmigrate: { condition: service_completed_successfully } }`,
so they refuse to start if either step fails.

For non-compose deploys, run both commands yourself as a CI step or
container init action:

```console
> SLIDETAP_DBURI=postgresql://... uv run slidetap-db upgrade
> SLIDETAP_DBURI=postgresql://... uv run slidetap-task-init-schema
```

Both commands are idempotent — safe to run on every boot.

#### Setting up the mappers

The stored mappers are set up by a deploy step too, run after the migrations
on every deploy, and not by the web app:

```console
> SLIDETAP_DBURI=postgresql://... SLIDETAP_TASK_APP=your_package uv run slidetap-mappers set-up
```

`SLIDETAP_TASK_APP` names the application's package, as it does for
`slidetap-task-worker`. The command imports its `cli_container` module, or else
its `container` module, and calls `create_container()`, a function taking no
arguments that returns a dishka `Container` with the `BaseProvider` and the
configuration (`--db-uri` can be
given instead of `SLIDETAP_DBURI`). The command gives the stored mappers the
family of their root, migrates the mappers whose attributes the schema
migrations move, and then injects the mapper sheets of the
`MapperInjectorInterface`, if one is provided. It is idempotent, and the
`example/docker-compose.yml` `dbmigrate` service runs it last.

#### How Procrastinate migrations are tracked

Procrastinate ships `schema.sql` (a snapshot for empty databases) and
numbered incremental migration files under `procrastinate/sql/migrations/`,
but provides no runner — its upstream guidance for non-Django stacks is to
apply the files by hand. `slidetap-task-init-schema` automates this with a
small slidetap-owned table:

```sql
CREATE TABLE slidetap_procrastinate_version (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    applied_version TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

On boot the script handles three cases:

* **No `procrastinate_jobs` table** — applies `schema.sql`, stamps the
  latest bundled migration filename.
* **Tables exist, no tracking row** — assumes the database was set up by a
  prior deploy at the same Procrastinate version, stamps the latest
  filename, prints a warning. Override by editing the row if your DB is
  actually older.
* **Tracking row present** — replays every migration file whose name sorts
  above the stamp, updating the stamp after each successful apply.

The runner lives in the SlideTap codebase (not Alembic) on purpose: if
Procrastinate is ever replaced by another task framework, the runner and
its tracking table can be removed in one commit without leaving dead
revisions in slidetap's Alembic history.

#### Bumping Procrastinate

When you bump `procrastinate` in `pyproject.toml`, the new release will
ship additional migration files in `procrastinate/sql/migrations/`. The
next `slidetap-task-init-schema` run will detect them by lexicographic
comparison against the stamp and apply them in order. Review the new
files first if the bump crosses a major version.

Tests give each test a database of its own that is made with
`Base.metadata.create_all` directly, and the app tests stamp it at `head`,
so they do not depend on Alembic or this runner, but still pass the startup
revision check. The database is a SQLite file unless `SLIDETAP_TEST_DBURI`
names a Postgres server, as it does in CI:

```console
> $env:SLIDETAP_TEST_DBURI = "postgresql://slidetap:slidetap@localhost:5432/slidetap"
> uv run pytest
```

Each test then gets a database of its own on that server, so the user needs
the right to create databases.

Other day-to-day commands:

```console
> uv run alembic revision --autogenerate -m "describe change"
> uv run alembic downgrade -1
> uv run alembic history
```

Always review autogenerated revisions before committing — Alembic detects most
column/table changes, but renames, enum changes, and JSON column tweaks may
need manual edits.

To create the baseline against an empty database:

```console
> SLIDETAP_DBURI=postgresql+psycopg://... uv run alembic revision --autogenerate -m "baseline"
```

If you already have a database populated by the previous `create_all`
bootstrap, stamp it as already-migrated once (per database) so the next
upgrade does not try to re-create the tables:

```console
> SLIDETAP_DBURI=postgresql://... uv run slidetap-db stamp
```

Stamp `head` (the default) if the schema already matches the current models,
or the baseline revision if it predates later migrations, which
`slidetap-db upgrade` then applies:

```console
> SLIDETAP_DBURI=postgresql://... uv run slidetap-db stamp 6b3c3c59c3e3
```

Like `slidetap-db upgrade`, this needs no `alembic.ini`, so it can be run in a
deployed container: `docker compose run --rm dbmigrate slidetap-db stamp`.
