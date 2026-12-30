from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from os import environ
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from gaitmate_api.db.base import Base
from gaitmate_api.db.models import (
    AuditEvent,
    CareRelationship,
    ClinicianProfile,
    Conversation,
    DerivedMetric,
    ExerciseAssignment,
    ExerciseLibraryItem,
    ExerciseLog,
    Message,
    MonitoringEvent,
    Notification,
    PatientProfile,
    PlanExercise,
    RecordingSession,
    RehabPlan,
    RehabPlanVersion,
    SensorReading,
    SensorSource,
    ThresholdPolicy,
    User,
)
from gaitmate_api.db.session import transaction
from gaitmate_api.seed import CLINICIAN_EMAIL, PATIENT_EMAIL, seed_demo_data
from gaitmate_api.services.state import (
    InvalidTransitionError,
    VersionConflictError,
    transition_monitoring_event,
    update_rehab_plan,
)

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Engine, Config]]:
    url = f"sqlite:///{tmp_path / 'schema.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "head")
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection: object, _connection_record: object) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys=ON")  # type: ignore[attr-defined]

    yield engine, config
    engine.dispose()


def _factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def _identity_pair(session: Session, suffix: str = "") -> tuple[User, User]:
    patient = User(email=f"patient{suffix}@example.test", password_hash="test-hash", role="patient")
    clinician = User(
        email=f"clinician{suffix}@example.test", password_hash="test-hash", role="clinician"
    )
    session.add_all([patient, clinician])
    session.flush()
    session.add_all(
        [
            PatientProfile(user_id=patient.id, display_name="Demo Patient"),
            ClinicianProfile(user_id=clinician.id, display_name="Demo Clinician"),
        ]
    )
    session.flush()
    return patient, clinician


def test_migration_roundtrip(database: tuple[Engine, Config]) -> None:
    engine, config = database
    assert len(inspect(engine).get_table_names()) == 21  # 20 domain tables + alembic_version
    assert all(
        foreign_key.ondelete == "RESTRICT"
        for table in Base.metadata.tables.values()
        for foreign_key in table.foreign_keys
    )
    command.check(config)
    command.downgrade(config, "base")
    assert inspect(engine).get_table_names() == ["alembic_version"]


def test_transaction_commits_and_rolls_back(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    with transaction(factory) as session:
        session.add(User(email="kept@example.test", password_hash="test-hash", role="patient"))

    with pytest.raises(RuntimeError), transaction(factory) as session:
        session.add(User(email="lost@example.test", password_hash="test-hash", role="patient"))
        session.flush()
        raise RuntimeError("abort")

    with factory() as session:
        assert [user.email for user in session.scalars(select(User).order_by(User.email))] == [
            "kept@example.test"
        ]


def test_roles_relationships_and_restrict_delete(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    with transaction(factory) as session:
        patient, clinician = _identity_pair(session)
        patient_id, clinician_id = patient.id, clinician.id
        session.add(CareRelationship(patient_id=patient_id, clinician_id=clinician_id))

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(ClinicianProfile(user_id=patient_id, display_name="Wrong role"))
        session.flush()

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(CareRelationship(patient_id=patient_id, clinician_id=clinician_id))
        session.flush()

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.delete(session.get(User, patient_id))
        session.flush()

    with pytest.raises(IntegrityError), transaction(factory) as session:
        relationship = session.scalar(select(CareRelationship))
        assert relationship is not None
        relationship.status = "inactive"
        session.flush()  # ended_at is required for inactive relationships


def test_domain_check_constraints_reject_invalid_rows(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(User(email="MixedCase@example.test", password_hash="test-hash", role="patient"))
        session.flush()

    with transaction(factory) as session:
        patient, _ = _identity_pair(session)
        patient_id = patient.id

    started_at = datetime(2026, 1, 12, 17, 0, tzinfo=UTC)
    with pytest.raises(IntegrityError), transaction(factory) as session:
        source = SensorSource(
            patient_id=patient_id, name="Invalid recording", kind="replay", provenance="fixture"
        )
        session.add(source)
        session.flush()
        session.add(
            RecordingSession(
                source_id=source.id,
                patient_id=patient_id,
                started_at=started_at,
                ended_at=started_at.replace(hour=16),
                provenance="fixture",
            )
        )
        session.flush()


def test_unique_constraints_prevent_domain_duplicates(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    started_at = datetime(2026, 1, 12, 17, 0, tzinfo=UTC)

    with transaction(factory) as session:
        patient, clinician = _identity_pair(session)
        relationship = CareRelationship(patient_id=patient.id, clinician_id=clinician.id)
        source = SensorSource(
            patient_id=patient.id, name="Demo replay", kind="replay", provenance="fixture"
        )
        session.add_all([relationship, source])
        session.flush()
        plan = RehabPlan(
            relationship_id=relationship.id,
            patient_id=patient.id,
            clinician_id=clinician.id,
            title="Demo plan",
        )
        recording = RecordingSession(
            source_id=source.id,
            patient_id=patient.id,
            started_at=started_at,
            provenance="fixture",
        )
        policy = ThresholdPolicy(
            relationship_id=relationship.id,
            patient_id=patient.id,
            clinician_id=clinician.id,
            ligament="ATFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("8.0"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v1",
            started_at=started_at,
        )
        session.add_all([plan, recording, policy])
        session.flush()
        session.add_all(
            [
                RehabPlanVersion(
                    plan_id=plan.id,
                    version_number=1,
                    authored_by_clinician_id=clinician.id,
                    summary="Initial",
                ),
                SensorReading(
                    session_id=recording.id,
                    sequence=0,
                    captured_at=started_at,
                    channel="ATFL-demo",
                    value=Decimal("2.3"),
                    unit="demo-unit",
                    provenance="fixture",
                ),
                Conversation(relationship_id=relationship.id),
            ]
        )
        session.flush()
        patient_id = patient.id
        clinician_id = clinician.id
        relationship_id = relationship.id
        plan_id = plan.id
        recording_id = recording.id

    duplicate_rows = (
        User(email="patient@example.test", password_hash="other-hash", role="patient"),
        RehabPlanVersion(
            plan_id=plan_id,
            version_number=1,
            authored_by_clinician_id=clinician_id,
            summary="Duplicate version",
        ),
        SensorReading(
            session_id=recording_id,
            sequence=0,
            captured_at=started_at,
            channel="ATFL-demo",
            value=Decimal("9.9"),
            unit="demo-unit",
            provenance="duplicate fixture row",
        ),
        ThresholdPolicy(
            relationship_id=relationship_id,
            patient_id=patient_id,
            clinician_id=clinician_id,
            ligament="ATFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("9.0"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v2",
            started_at=started_at,
        ),
        Conversation(relationship_id=relationship_id),
    )
    for duplicate in duplicate_rows:
        with pytest.raises(IntegrityError), transaction(factory) as session:
            session.add(duplicate)
            session.flush()


def test_composite_relationship_constraints_reject_cross_owner_links(
    database: tuple[Engine, Config],
) -> None:
    engine, _ = database
    factory = _factory(engine)
    observed_at = datetime(2026, 1, 12, 17, 0, tzinfo=UTC)

    with transaction(factory) as session:
        first_patient, first_clinician = _identity_pair(session, "-first")
        second_patient, second_clinician = _identity_pair(session, "-second")
        first_relationship = CareRelationship(
            patient_id=first_patient.id, clinician_id=first_clinician.id
        )
        first_source = SensorSource(
            patient_id=first_patient.id, name="First replay", kind="replay", provenance="fixture"
        )
        second_source = SensorSource(
            patient_id=second_patient.id,
            name="Second replay",
            kind="replay",
            provenance="fixture",
        )
        session.add_all([first_relationship, first_source, second_source])
        session.flush()
        first_recording = RecordingSession(
            source_id=first_source.id,
            patient_id=first_patient.id,
            started_at=observed_at,
            provenance="fixture",
        )
        second_recording = RecordingSession(
            source_id=second_source.id,
            patient_id=second_patient.id,
            started_at=observed_at,
            provenance="fixture",
        )
        first_policy = ThresholdPolicy(
            relationship_id=first_relationship.id,
            patient_id=first_patient.id,
            clinician_id=first_clinician.id,
            ligament="ATFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("8.0"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v1",
            started_at=observed_at,
        )
        session.add_all([first_recording, second_recording, first_policy])
        session.flush()
        first_reading = SensorReading(
            session_id=first_recording.id,
            sequence=0,
            captured_at=observed_at,
            channel="ATFL-demo",
            value=Decimal("8.1"),
            unit="demo-unit",
            provenance="fixture",
        )
        session.add(first_reading)
        session.flush()
        second_patient_id = second_patient.id
        second_clinician_id = second_clinician.id
        relationship_id = first_relationship.id
        first_policy_id = first_policy.id
        first_reading_id = first_reading.id
        second_recording_id = second_recording.id

    cross_owner_rows = (
        RehabPlan(
            relationship_id=relationship_id,
            patient_id=second_patient_id,
            clinician_id=second_clinician_id,
            title="Cross-owner plan",
        ),
        ThresholdPolicy(
            relationship_id=relationship_id,
            patient_id=second_patient_id,
            clinician_id=second_clinician_id,
            ligament="CFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("8.0"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v1",
            started_at=observed_at,
        ),
        MonitoringEvent(
            patient_id=second_patient_id,
            policy_id=first_policy_id,
            session_id=second_recording_id,
            observed_at=observed_at,
            observed_value=Decimal("8.1"),
            unit="demo-unit",
            analysis_version="demo-v1",
            explanation="Cross-owner event",
        ),
        DerivedMetric(
            session_id=second_recording_id,
            reading_id=first_reading_id,
            measured_at=observed_at,
            ligament="ATFL",
            name="max_strain",
            value=Decimal("8.1"),
            unit="demo-unit",
            analysis_version="demo-v1",
            provenance="cross-owner metric",
        ),
    )
    for cross_owner_row in cross_owner_rows:
        with pytest.raises(IntegrityError), transaction(factory) as session:
            session.add(cross_owner_row)
            session.flush()


def test_recording_cannot_claim_another_patients_source(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    with transaction(factory) as session:
        patient, _ = _identity_pair(session)
        other = User(email="other@example.test", password_hash="test-hash", role="patient")
        session.add(other)
        session.flush()
        session.add(PatientProfile(user_id=other.id, display_name="Other Patient"))
        source = SensorSource(
            patient_id=patient.id, name="Demo CSV", kind="replay", provenance="fixture"
        )
        session.add(source)
        session.flush()
        source_id, other_id = source.id, other.id

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(
            RecordingSession(
                source_id=source_id,
                patient_id=other_id,
                started_at=datetime.now(UTC),
                provenance="fixture",
            )
        )
        session.flush()


def test_published_plan_and_exercises_are_immutable(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    with transaction(factory) as session:
        patient, clinician = _identity_pair(session)
        relationship = CareRelationship(patient_id=patient.id, clinician_id=clinician.id)
        library_item = ExerciseLibraryItem(
            created_by_clinician_id=clinician.id,
            slug="ankle-mobility",
            name="Ankle mobility",
            instructions="Demo only",
        )
        session.add_all([relationship, library_item])
        session.flush()
        plan = RehabPlan(
            relationship_id=relationship.id,
            patient_id=patient.id,
            clinician_id=clinician.id,
            title="Demo plan",
        )
        session.add(plan)
        session.flush()
        version = RehabPlanVersion(
            plan_id=plan.id,
            version_number=1,
            authored_by_clinician_id=clinician.id,
            summary="Initial",
        )
        session.add(version)
        session.flush()
        exercise = PlanExercise(version_id=version.id, library_item_id=library_item.id, position=0)
        session.add(exercise)
        session.flush()
        plan_id, version_id, library_id, exercise_id = (
            plan.id,
            version.id,
            library_item.id,
            exercise.id,
        )

    with transaction(factory) as session:
        other_clinician = User(
            email="other-clinician@example.test", password_hash="test-hash", role="clinician"
        )
        session.add(other_clinician)
        session.flush()
        session.add(ClinicianProfile(user_id=other_clinician.id, display_name="Other Clinician"))
        other_clinician_id = other_clinician.id

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(
            RehabPlanVersion(
                plan_id=plan_id,
                version_number=2,
                authored_by_clinician_id=other_clinician_id,
                summary="Wrong author",
            )
        )
        session.flush()

    with transaction(factory) as session:
        version = session.get(RehabPlanVersion, version_id)
        assert version is not None
        version.published_at = datetime.now(UTC)

    with pytest.raises(IntegrityError), transaction(factory) as session:
        version = session.get(RehabPlanVersion, version_id)
        assert version is not None
        version.summary = "Changed"
        session.flush()

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.add(PlanExercise(version_id=version_id, library_item_id=library_id, position=1))
        session.flush()

    with pytest.raises(IntegrityError), transaction(factory) as session:
        exercise = session.get(PlanExercise, exercise_id)
        assert exercise is not None
        exercise.position = 2
        session.flush()


def test_plan_versions_reject_stale_writes_and_preserve_creation_time(
    database: tuple[Engine, Config],
) -> None:
    engine, _ = database
    factory = _factory(engine)
    with transaction(factory) as session:
        patient, clinician = _identity_pair(session)
        relationship = CareRelationship(patient_id=patient.id, clinician_id=clinician.id)
        session.add(relationship)
        session.flush()
        plan = RehabPlan(
            relationship_id=relationship.id,
            patient_id=patient.id,
            clinician_id=clinician.id,
            title="Original",
        )
        session.add(plan)
        session.flush()
        plan_id = plan.id
        created_at = plan.created_at
        assert plan.row_version == 1

    with factory() as first, factory() as second:
        first_plan = first.get(RehabPlan, plan_id)
        second_plan = second.get(RehabPlan, plan_id)
        assert first_plan is not None and second_plan is not None
        saved = update_rehab_plan(first, plan_id, 1, title="First edit")
        assert saved.row_version == 2
        first.commit()
        with pytest.raises(VersionConflictError):
            update_rehab_plan(second, plan_id, 1, title="Stale edit")
        second.rollback()

    with transaction(factory) as session:
        plan = session.get(RehabPlan, plan_id)
        assert plan is not None
        assert plan.title == "First edit"
        assert plan.created_at == created_at
        assert plan.updated_at >= plan.created_at
        with pytest.raises(VersionConflictError):
            update_rehab_plan(session, plan_id, 1, title="Old form")

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.execute(update(RehabPlan).where(RehabPlan.id == plan_id).values(title="No version"))

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.execute(
            update(RehabPlan)
            .where(RehabPlan.id == plan_id)
            .values(
                created_at=datetime(2000, 1, 1, tzinfo=UTC), row_version=RehabPlan.row_version + 1
            )
        )


def _monitoring_event(factory: sessionmaker[Session], suffix: str = "") -> tuple[UUID, UUID]:
    with transaction(factory) as session:
        patient, clinician = _identity_pair(session, suffix)
        relationship = CareRelationship(patient_id=patient.id, clinician_id=clinician.id)
        source = SensorSource(
            patient_id=patient.id, name="Demo replay", kind="replay", provenance="fixture"
        )
        session.add_all([relationship, source])
        session.flush()
        recording = RecordingSession(
            source_id=source.id,
            patient_id=patient.id,
            started_at=datetime.now(UTC),
            provenance="fixture",
        )
        policy = ThresholdPolicy(
            relationship_id=relationship.id,
            patient_id=patient.id,
            clinician_id=clinician.id,
            ligament="ATFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("8.0"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v1",
            started_at=datetime.now(UTC),
        )
        session.add_all([recording, policy])
        session.flush()
        monitoring_event = MonitoringEvent(
            patient_id=patient.id,
            policy_id=policy.id,
            session_id=recording.id,
            observed_at=datetime.now(UTC),
            observed_value=Decimal("8.1"),
            unit="demo-unit",
            analysis_version="demo-v1",
            explanation="Demo threshold crossed",
        )
        session.add(monitoring_event)
        session.flush()
        return monitoring_event.id, clinician.id


def test_event_transition_sequence_and_actor(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    event_id, clinician_id = _monitoring_event(factory)

    with transaction(factory) as session:
        with pytest.raises(InvalidTransitionError):
            transition_monitoring_event(session, event_id, 1, "resolved", clinician_id)
        with pytest.raises(PermissionError):
            transition_monitoring_event(session, event_id, 1, "acknowledged", uuid4())
        acknowledged = transition_monitoring_event(
            session, event_id, 1, "acknowledged", clinician_id
        )
        assert acknowledged.status == "acknowledged"
        assert acknowledged.row_version == 2
        assert acknowledged.acknowledged_at is not None
        assert acknowledged.acknowledged_by_clinician_id == clinician_id
        assert acknowledged.resolved_at is None

    with transaction(factory) as session:
        with pytest.raises(VersionConflictError):
            transition_monitoring_event(session, event_id, 1, "resolved", clinician_id)
        resolved = transition_monitoring_event(session, event_id, 2, "resolved", clinician_id)
        assert resolved.status == "resolved"
        assert resolved.row_version == 3
        assert resolved.resolved_at is not None
        assert resolved.resolved_at >= resolved.acknowledged_at
        assert resolved.resolved_by_clinician_id == clinician_id
        with pytest.raises(InvalidTransitionError):
            transition_monitoring_event(session, event_id, 3, "acknowledged", clinician_id)

    with pytest.raises(IntegrityError), transaction(factory) as session:
        session.execute(
            update(MonitoringEvent)
            .where(MonitoringEvent.id == event_id)
            .values(status="open", row_version=MonitoringEvent.row_version + 1)
        )


def test_database_rejects_skipping_acknowledgement(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)
    event_id, clinician_id = _monitoring_event(factory)

    with pytest.raises(IntegrityError), transaction(factory) as session:
        monitoring_event = session.get(MonitoringEvent, event_id)
        assert monitoring_event is not None
        monitoring_event.status = "resolved"
        monitoring_event.acknowledged_at = datetime.now(UTC)
        monitoring_event.acknowledged_by_clinician_id = clinician_id
        monitoring_event.resolved_at = datetime.now(UTC)
        monitoring_event.resolved_by_clinician_id = clinician_id
        session.flush()


def test_postgres_timestamp_and_event_guards() -> None:
    url = environ.get("GAITMATE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("PostgreSQL test URL not configured")
    engine = create_engine(url)
    factory = _factory(engine)
    suffix = f"-{uuid4().hex}"
    past = datetime(2000, 1, 1, tzinfo=UTC)
    try:
        with transaction(factory) as session:
            user = User(
                email=f"timestamp{suffix}@example.test",
                password_hash="test-hash",
                role="patient",
                created_at=past,
                updated_at=past,
            )
            session.add(user)
            session.flush()
            session.refresh(user)
            assert user.created_at > past
            assert user.updated_at > past

        event_id, clinician_id = _monitoring_event(factory, suffix)
        with pytest.raises(IntegrityError), transaction(factory) as session:
            monitoring_event = session.get(MonitoringEvent, event_id)
            assert monitoring_event is not None
            monitoring_event.status = "resolved"
            monitoring_event.acknowledged_at = past
            monitoring_event.acknowledged_by_clinician_id = clinician_id
            monitoring_event.resolved_at = past
            monitoring_event.resolved_by_clinician_id = clinician_id
            session.flush()

        with transaction(factory) as session:
            acknowledged = transition_monitoring_event(
                session, event_id, 1, "acknowledged", clinician_id
            )
            assert acknowledged.acknowledged_at is not None
            assert acknowledged.acknowledged_at > past

        with transaction(factory) as session:
            first_seed = seed_demo_data(session)
            assert first_seed.created_rows == 29
        with transaction(factory) as session:
            second_seed = seed_demo_data(session)
            assert second_seed.created_rows == 0
    finally:
        engine.dispose()


def test_demo_seed_repeated_runs_preserve_exact_row_identity(
    database: tuple[Engine, Config],
) -> None:
    engine, _ = database
    factory = _factory(engine)

    with transaction(factory) as session:
        first = seed_demo_data(session)
        first_ids = {
            table.name: frozenset(session.scalars(select(table.c.id)))
            for table in Base.metadata.sorted_tables
        }

    with transaction(factory) as session:
        second = seed_demo_data(session)
        second_ids = {
            table.name: frozenset(session.scalars(select(table.c.id)))
            for table in Base.metadata.sorted_tables
        }

    assert first.created_rows == 29
    assert second.created_rows == 0
    assert second == type(second)(
        patient_id=first.patient_id,
        clinician_id=first.clinician_id,
        relationship_id=first.relationship_id,
        plan_id=first.plan_id,
        created_rows=0,
    )
    assert second_ids == first_ids
    assert set(first_ids) == set(Base.metadata.tables)
    assert sum(map(len, first_ids.values())) == first.created_rows


def test_demo_seed_is_complete_and_idempotent(database: tuple[Engine, Config]) -> None:
    engine, _ = database
    factory = _factory(engine)

    with transaction(factory) as session:
        first = seed_demo_data(session)
        assert first.created_rows == 29

    with transaction(factory) as session:
        patient_profile = session.scalar(
            select(PatientProfile).where(PatientProfile.user_id == first.patient_id)
        )
        relationship = session.get(CareRelationship, first.relationship_id)
        plan = session.get(RehabPlan, first.plan_id)
        assert patient_profile is not None and relationship is not None and plan is not None
        patient_profile.display_name = "Changed locally"
        relationship.status = "inactive"
        relationship.ended_at = datetime.now(UTC)
        plan.title = "Changed locally"

    with transaction(factory) as session:
        second = seed_demo_data(session)
        assert second.patient_id == first.patient_id
        assert second.clinician_id == first.clinician_id
        assert second.relationship_id == first.relationship_id
        assert second.plan_id == first.plan_id
        assert second.created_rows == 0

    with factory() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 2
        assert set(session.scalars(select(User.email))) == {PATIENT_EMAIL, CLINICIAN_EMAIL}
        relationship = session.get(CareRelationship, first.relationship_id)
        assert relationship is not None
        assert relationship.status == "active"
        assert relationship.patient_id == first.patient_id
        assert relationship.clinician_id == first.clinician_id

        patient_profile = session.scalar(
            select(PatientProfile).where(PatientProfile.user_id == first.patient_id)
        )
        assert patient_profile is not None
        assert patient_profile.display_name == "Maya Rivera (Fictional)"
        assert patient_profile.affected_side == "right"
        assert patient_profile.rehabilitation_started_on == date(2026, 1, 5)
        assert patient_profile.limitations
        assert patient_profile.rehabilitation_goals

        assert session.scalar(select(func.count()).select_from(ExerciseLibraryItem)) == 3
        assert session.scalar(select(func.count()).select_from(RehabPlan)) == 1
        plan = session.get(RehabPlan, first.plan_id)
        assert plan is not None
        assert plan.title == "Right Ankle Stability — Demo Plan"
        plan_version = session.scalar(select(RehabPlanVersion))
        assert plan_version is not None
        assert plan_version.published_at is not None
        assert session.scalar(select(func.count()).select_from(PlanExercise)) == 3
        assert session.scalar(select(func.count()).select_from(ExerciseAssignment)) == 2
        assert session.scalar(select(func.count()).select_from(ExerciseLog)) == 1
        assert session.scalar(select(func.count()).select_from(Message)) == 2
        assert session.scalar(select(func.count()).select_from(RecordingSession)) == 1
        assert session.scalar(select(func.count()).select_from(DerivedMetric)) == 1
        monitoring_event = session.scalar(select(MonitoringEvent))
        assert monitoring_event is not None
        assert monitoring_event.status == "acknowledged"
        assert monitoring_event.acknowledged_by_clinician_id == first.clinician_id
        assert session.scalar(select(func.count()).select_from(Notification)) == 1
        assert session.scalar(select(func.count()).select_from(AuditEvent)) == 3
