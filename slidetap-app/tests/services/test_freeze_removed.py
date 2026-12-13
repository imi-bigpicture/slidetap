"""Tests for what is out of a batch being locked as it processes images.

Against a real SQLite database, with validation saying every batch is valid,
since what is tested is which items end up locked, not whether a batch may be.
"""

import datetime
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from decoy import Decoy, matchers
from slidetap_example import ExampleSchema

from slidetap.application_policy import ApplicationPolicy
from slidetap.model import (
    BatchCreate,
    BatchStatus,
    BatchValidation,
    Dataset,
    Project,
    Sample,
)
from slidetap.services import (
    BatchService,
    DatabaseService,
    ReviewService,
    SchemaService,
    ValidationService,
    VerificationService,
)


@pytest.fixture()
def schema_service(
    schema: ExampleSchema, schema_service_of: Callable[..., SchemaService]
) -> SchemaService:
    return schema_service_of(schema)


@pytest.fixture()
def validation_service(decoy: Decoy) -> ValidationService:
    validation_service = decoy.mock(cls=ValidationService)
    decoy.when(
        validation_service.get_validation_for_batch(matchers.Anything())
    ).then_return(BatchValidation(valid=True, uid=uuid4(), non_valid_items=[]))
    return validation_service


@pytest.fixture()
def batch_service(
    schema_service: SchemaService,
    stored_database_service: DatabaseService,
    validation_service: ValidationService,
) -> BatchService:
    review_service = ReviewService(
        schema_service, validation_service, stored_database_service
    )
    return BatchService(
        schema_service,
        validation_service,
        stored_database_service,
        review_service,
        VerificationService(schema_service, stored_database_service, review_service),
        application_policy=ApplicationPolicy(),
    )


@pytest.fixture()
def batch_uid(stored_database_service: DatabaseService, schema: ExampleSchema) -> UUID:
    dataset = Dataset(uid=uuid4(), name="dataset", schema_uid=schema.dataset.uid)
    project = Project(
        uid=uuid4(),
        name="project",
        root_schema_uid=schema.uid,
        schema_uid=schema.project.uid,
        dataset_uid=dataset.uid,
        created=datetime.datetime(2026, 1, 1),
    )
    with stored_database_service.get_session() as session:
        stored_database_service.add_dataset(session, dataset)
        stored_database_service.add_project(session, project)
        batch = stored_database_service.add_batch(
            session, BatchCreate(name="batch", project_uid=project.uid)
        )
        batch.status = BatchStatus.IMAGE_POST_PROCESSING_COMPLETE
        session.commit()
        return batch.uid


@pytest.fixture()
def patients(
    stored_database_service: DatabaseService, schema: ExampleSchema, batch_uid: UUID
) -> dict[str, UUID]:
    """Two patients in the batch, one of them taken out of the project."""
    uids: dict[str, UUID] = {}
    with stored_database_service.get_session() as session:
        batch = stored_database_service.get_batch(session, batch_uid)
        for identifier in ("kept", "removed"):
            patient = Sample(
                uid=uuid4(),
                identifier=identifier,
                dataset_uid=batch.project.dataset_uid,
                batch_uid=batch_uid,
                schema_uid=schema.patient_schema_uid,
            )
            stored_database_service.add_item(session, patient, [], [])
            uids[identifier] = patient.uid
        session.commit()
        stored_database_service.get_item(session, uids["removed"]).selected = False
        session.commit()
    return uids


def _locked(
    stored_database_service: DatabaseService, patients: dict[str, UUID]
) -> set[str]:
    with stored_database_service.get_session() as session:
        return {
            identifier
            for identifier, uid in patients.items()
            if stored_database_service.get_item(session, uid).locked
        }


@pytest.mark.unittest
class TestFreezeRemoved:
    def test_what_is_out_of_the_project_is_locked_and_kept(
        self,
        batch_service: BatchService,
        stored_database_service: DatabaseService,
        patients: dict[str, UUID],
        batch_uid: UUID,
    ):
        # Arrange

        # Act
        with stored_database_service.get_session() as session:
            frozen = batch_service.freeze_removed(
                stored_database_service.get_batch(session, batch_uid), session
            )
            session.commit()

        # Assert
        assert frozen == 1
        assert _locked(stored_database_service, patients) == {"removed"}
        with stored_database_service.get_session() as session:
            assert (
                stored_database_service.get_optional_item(session, patients["removed"])
                is not None
            )

    def test_reopening_the_batch_leaves_what_is_out_locked(
        self,
        batch_service: BatchService,
        stored_database_service: DatabaseService,
        patients: dict[str, UUID],
        batch_uid: UUID,
    ):
        """A reopened batch is still past processing images, so what was out
        then can still not be put back."""
        # Arrange
        with stored_database_service.get_session() as session:
            batch_service.freeze_removed(
                stored_database_service.get_batch(session, batch_uid), session
            )
            session.commit()
        batch_service.set_as_locked(batch_uid)
        assert _locked(stored_database_service, patients) == {"kept", "removed"}

        # Act
        batch_service.reopen(batch_uid)

        # Assert
        assert _locked(stored_database_service, patients) == {"removed"}
