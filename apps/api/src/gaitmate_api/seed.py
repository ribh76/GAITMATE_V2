from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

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
from gaitmate_api.services.state import transition_monitoring_event

SEED_NAMESPACE = UUID("32ab3771-bbdf-4a9c-a423-4249cc4d8cc1")
SCENARIO_START = datetime(2026, 1, 12, 17, 0, tzinfo=UTC)
PATIENT_EMAIL = "maya.rivera.patient@example.test"
CLINICIAN_EMAIL = "elena.park.clinician@example.test"
UNUSABLE_PASSWORD_HASH = "!demo-login-not-configured"


def seed_id(name: str) -> UUID:
    return uuid5(SEED_NAMESPACE, name)


@dataclass(frozen=True)
class SeedResult:
    patient_id: UUID
    clinician_id: UUID
    relationship_id: UUID
    plan_id: UUID
    created_rows: int


class SeedConflictError(RuntimeError):
    """A deterministic demo identifier is occupied by incompatible data."""


def _add_if_missing(session: Session, row: object, row_id: UUID) -> tuple[object, bool]:
    existing = session.get(type(row), row_id)
    if existing is not None:
        return existing, False
    session.add(row)
    session.flush()
    return row, True


def _assert_value(row: object, field: str, expected: object) -> None:
    actual = getattr(row, field)
    if actual != expected:
        raise SeedConflictError(
            f"Demo seed conflict for {type(row).__name__}.{field}: "
            f"expected {expected!r}, found {actual!r}"
        )


def _sync(row: object, **values: object) -> None:
    for field, value in values.items():
        setattr(row, field, value)


def seed_demo_data(session: Session) -> SeedResult:
    """Create or reconcile the fixed fictional demo story in the current transaction."""
    created = 0
    patient_id = seed_id("user:patient")
    clinician_id = seed_id("user:clinician")

    patient, was_created = _add_if_missing(
        session,
        User(
            id=patient_id,
            email=PATIENT_EMAIL,
            password_hash=UNUSABLE_PASSWORD_HASH,
            role="patient",
        ),
        patient_id,
    )
    created += was_created
    _assert_value(patient, "email", PATIENT_EMAIL)
    _assert_value(patient, "role", "patient")
    _sync(patient, status="active", password_hash=UNUSABLE_PASSWORD_HASH)

    clinician, was_created = _add_if_missing(
        session,
        User(
            id=clinician_id,
            email=CLINICIAN_EMAIL,
            password_hash=UNUSABLE_PASSWORD_HASH,
            role="clinician",
        ),
        clinician_id,
    )
    created += was_created
    _assert_value(clinician, "email", CLINICIAN_EMAIL)
    _assert_value(clinician, "role", "clinician")
    _sync(clinician, status="active", password_hash=UNUSABLE_PASSWORD_HASH)

    patient_profile_id = seed_id("profile:patient")
    patient_profile, was_created = _add_if_missing(
        session,
        PatientProfile(
            id=patient_profile_id,
            user_id=patient_id,
            display_name="Maya Rivera (Fictional)",
        ),
        patient_profile_id,
    )
    created += was_created
    _assert_value(patient_profile, "user_id", patient_id)
    _sync(
        patient_profile,
        display_name="Maya Rivera (Fictional)",
        timezone="America/Los_Angeles",
        affected_side="right",
        rehabilitation_started_on=date(2026, 1, 5),
        limitations="Simulated lateral ankle discomfort with prolonged walking and stairs.",
        rehabilitation_goals="Comfortably walk 30 minutes and return to recreational hiking.",
    )

    clinician_profile_id = seed_id("profile:clinician")
    clinician_profile, was_created = _add_if_missing(
        session,
        ClinicianProfile(
            id=clinician_profile_id,
            user_id=clinician_id,
            display_name="Dr. Elena Park (Fictional)",
        ),
        clinician_profile_id,
    )
    created += was_created
    _assert_value(clinician_profile, "user_id", clinician_id)
    _sync(
        clinician_profile,
        display_name="Dr. Elena Park (Fictional)",
        organization="GaitMate Demo Rehabilitation Clinic",
    )

    relationship_id = seed_id("care-relationship")
    relationship, was_created = _add_if_missing(
        session,
        CareRelationship(
            id=relationship_id,
            patient_id=patient_id,
            clinician_id=clinician_id,
        ),
        relationship_id,
    )
    created += was_created
    _assert_value(relationship, "patient_id", patient_id)
    _assert_value(relationship, "clinician_id", clinician_id)
    _sync(relationship, status="active", ended_at=None)

    exercises = _seed_exercise_catalog(session, clinician_id)
    created += sum(was_created for _, was_created in exercises.values())
    plan_id, plan_created = _seed_initial_plan(
        session, patient_id, clinician_id, relationship_id, exercises
    )
    created += plan_created
    created += _seed_representative_history(
        session, patient_id, clinician_id, relationship_id, plan_id
    )
    session.flush()
    return SeedResult(patient_id, clinician_id, relationship_id, plan_id, created)


def _seed_exercise_catalog(
    session: Session, clinician_id: UUID
) -> dict[str, tuple[ExerciseLibraryItem, bool]]:
    definitions = {
        "ankle-alphabet": (
            "Ankle Alphabet",
            "Trace the alphabet slowly with the right foot while seated.",
        ),
        "banded-eversion": (
            "Banded Ankle Eversion",
            "Move the right forefoot outward against light resistance; stop if discomfort rises.",
        ),
        "single-leg-balance": (
            "Supported Single-Leg Balance",
            "Balance on the right leg near a stable support, using it as needed.",
        ),
    }
    result: dict[str, tuple[ExerciseLibraryItem, bool]] = {}
    for slug, (name, instructions) in definitions.items():
        row_id = seed_id(f"exercise:{slug}")
        row, created = _add_if_missing(
            session,
            ExerciseLibraryItem(
                id=row_id,
                created_by_clinician_id=clinician_id,
                slug=slug,
                name=name,
                instructions=instructions,
            ),
            row_id,
        )
        assert isinstance(row, ExerciseLibraryItem)
        _assert_value(row, "slug", slug)
        _assert_value(row, "created_by_clinician_id", clinician_id)
        _sync(row, name=name, instructions=instructions, is_active=True)
        result[slug] = (row, created)
    return result


def _seed_initial_plan(
    session: Session,
    patient_id: UUID,
    clinician_id: UUID,
    relationship_id: UUID,
    exercises: dict[str, tuple[ExerciseLibraryItem, bool]],
) -> tuple[UUID, int]:
    created = 0
    plan_id = seed_id("rehab-plan")
    plan, was_created = _add_if_missing(
        session,
        RehabPlan(
            id=plan_id,
            relationship_id=relationship_id,
            patient_id=patient_id,
            clinician_id=clinician_id,
            title="Right Ankle Stability — Demo Plan",
            status="active",
        ),
        plan_id,
    )
    created += was_created
    _assert_value(plan, "patient_id", patient_id)
    _assert_value(plan, "clinician_id", clinician_id)
    _assert_value(plan, "relationship_id", relationship_id)
    _sync(plan, title="Right Ankle Stability — Demo Plan", status="active")

    version_id = seed_id("rehab-plan-version:1")
    version, was_created = _add_if_missing(
        session,
        RehabPlanVersion(
            id=version_id,
            plan_id=plan_id,
            version_number=1,
            authored_by_clinician_id=clinician_id,
            summary="Initial fictional plan for mobility, eversion strength, and balance.",
        ),
        version_id,
    )
    created += was_created
    assert isinstance(version, RehabPlanVersion)
    _assert_value(version, "plan_id", plan_id)
    _assert_value(version, "version_number", 1)

    prescriptions = (
        ("ankle-alphabet", 0, 1, 1, None, "Complete one controlled alphabet."),
        ("banded-eversion", 1, 3, 10, None, "Use light resistance."),
        ("single-leg-balance", 2, 3, None, 20, "Keep a stable support within reach."),
    )
    for slug, position, sets, repetitions, hold_seconds, notes in prescriptions:
        plan_exercise_id = seed_id(f"plan-exercise:{slug}")
        plan_exercise, row_created = _add_if_missing(
            session,
            PlanExercise(
                id=plan_exercise_id,
                version_id=version_id,
                library_item_id=exercises[slug][0].id,
                position=position,
                sets=sets,
                repetitions=repetitions,
                hold_seconds=hold_seconds,
                clinician_notes=notes,
            ),
            plan_exercise_id,
        )
        created += row_created
        _assert_value(plan_exercise, "version_id", version_id)
        _assert_value(plan_exercise, "library_item_id", exercises[slug][0].id)

    if version.published_at is None:
        version.published_at = SCENARIO_START
        session.flush()
    return plan_id, created


def _seed_representative_history(
    session: Session,
    patient_id: UUID,
    clinician_id: UUID,
    relationship_id: UUID,
    plan_id: UUID,
) -> int:
    created = 0
    assignment_id = seed_id("assignment:ankle-alphabet:completed")
    assignment, was_created = _add_if_missing(
        session,
        ExerciseAssignment(
            id=assignment_id,
            plan_exercise_id=seed_id("plan-exercise:ankle-alphabet"),
            scheduled_for=date(2026, 1, 10),
            status="completed",
        ),
        assignment_id,
    )
    created += was_created
    _sync(assignment, status="completed")

    log_id = seed_id("exercise-log:ankle-alphabet:completed")
    _, was_created = _add_if_missing(
        session,
        ExerciseLog(
            id=log_id,
            assignment_id=assignment_id,
            recorded_by_patient_id=patient_id,
            completed_at=SCENARIO_START - timedelta(days=2),
            discomfort_score=2,
            note="Fictional demo: mild tightness near the end, resolved after rest.",
        ),
        log_id,
    )
    created += was_created

    pending_assignment_id = seed_id("assignment:banded-eversion:assigned")
    _, was_created = _add_if_missing(
        session,
        ExerciseAssignment(
            id=pending_assignment_id,
            plan_exercise_id=seed_id("plan-exercise:banded-eversion"),
            scheduled_for=date(2026, 1, 13),
        ),
        pending_assignment_id,
    )
    created += was_created

    conversation_id = seed_id("conversation")
    _, was_created = _add_if_missing(
        session,
        Conversation(id=conversation_id, relationship_id=relationship_id),
        conversation_id,
    )
    created += was_created
    for key, sender_id, body, sent_at in (
        (
            "patient-check-in",
            patient_id,
            "Fictional demo check-in: the ankle felt mildly tight after the balance exercise.",
            SCENARIO_START - timedelta(days=1, hours=2),
        ),
        (
            "clinician-reply",
            clinician_id,
            "Fictional demo reply: use the support and stop if discomfort increases.",
            SCENARIO_START - timedelta(days=1, hours=1),
        ),
    ):
        message_id = seed_id(f"message:{key}")
        _, was_created = _add_if_missing(
            session,
            Message(
                id=message_id,
                conversation_id=conversation_id,
                sender_id=sender_id,
                body=body,
                sent_at=sent_at,
            ),
            message_id,
        )
        created += was_created

    source_id = seed_id("sensor-source:demo-replay")
    _, was_created = _add_if_missing(
        session,
        SensorSource(
            id=source_id,
            patient_id=patient_id,
            name="DEMO REPLAY — ankle fixture",
            kind="replay",
            provenance="fixtures/biosensor-data.csv; units and clinical validity unverified",
        ),
        source_id,
    )
    created += was_created
    recording_id = seed_id("recording-session:representative")
    _, was_created = _add_if_missing(
        session,
        RecordingSession(
            id=recording_id,
            source_id=source_id,
            patient_id=patient_id,
            started_at=SCENARIO_START,
            ended_at=SCENARIO_START + timedelta(seconds=2),
            provenance="Deterministic fictional demo replay",
            sample_rate_hz=Decimal("1.000"),
        ),
        recording_id,
    )
    created += was_created
    reading_id = seed_id("sensor-reading:atfl:0")
    _, was_created = _add_if_missing(
        session,
        SensorReading(
            id=reading_id,
            session_id=recording_id,
            sequence=0,
            captured_at=SCENARIO_START,
            channel="ATFL-demo",
            value=Decimal("2.300000"),
            unit="demo-unit",
            provenance="Representative fictional value; not a clinical measurement",
        ),
        reading_id,
    )
    created += was_created
    metric_id = seed_id("derived-metric:atfl:max")
    _, was_created = _add_if_missing(
        session,
        DerivedMetric(
            id=metric_id,
            session_id=recording_id,
            reading_id=reading_id,
            measured_at=SCENARIO_START,
            ligament="ATFL",
            name="max_strain",
            value=Decimal("2.300000"),
            unit="demo-unit",
            analysis_version="demo-v1",
            provenance="Deterministic fixture-derived demonstration metric",
        ),
        metric_id,
    )
    created += was_created

    policy_id = seed_id("threshold-policy:atfl:max:v1")
    _, was_created = _add_if_missing(
        session,
        ThresholdPolicy(
            id=policy_id,
            relationship_id=relationship_id,
            patient_id=patient_id,
            clinician_id=clinician_id,
            ligament="ATFL",
            metric_name="max_strain",
            comparator="gte",
            threshold_value=Decimal("2.200000"),
            unit="demo-unit",
            version=1,
            analysis_version="demo-v1",
            started_at=SCENARIO_START - timedelta(days=7),
        ),
        policy_id,
    )
    created += was_created
    event_id = seed_id("monitoring-event:representative")
    monitoring_event, was_created = _add_if_missing(
        session,
        MonitoringEvent(
            id=event_id,
            patient_id=patient_id,
            policy_id=policy_id,
            session_id=recording_id,
            metric_id=metric_id,
            observed_at=SCENARIO_START,
            observed_value=Decimal("2.300000"),
            unit="demo-unit",
            analysis_version="demo-v1",
            explanation="Demo threshold crossed by a fixture-derived value; not a diagnosis.",
        ),
        event_id,
    )
    created += was_created
    assert isinstance(monitoring_event, MonitoringEvent)
    if monitoring_event.status == "open":
        transition_monitoring_event(
            session, event_id, monitoring_event.row_version, "acknowledged", clinician_id
        )

    notification_id = seed_id("notification:representative-event")
    _, was_created = _add_if_missing(
        session,
        Notification(
            id=notification_id,
            recipient_id=clinician_id,
            event_id=event_id,
            kind="monitoring_event",
            title="Demo monitoring threshold event",
        ),
        notification_id,
    )
    created += was_created
    for key, actor_id, action, subject_type, subject_id in (
        ("plan-published", clinician_id, "rehab_plan.published", "rehab_plan", plan_id),
        (
            "exercise-completed",
            patient_id,
            "exercise.completed",
            "exercise_assignment",
            assignment_id,
        ),
        (
            "event-acknowledged",
            clinician_id,
            "monitoring_event.acknowledged",
            "monitoring_event",
            event_id,
        ),
    ):
        audit_id = seed_id(f"audit:{key}")
        _, was_created = _add_if_missing(
            session,
            AuditEvent(
                id=audit_id,
                actor_id=actor_id,
                action=action,
                subject_type=subject_type,
                subject_id=subject_id,
                details={"scenario": "fictional-demo"},
            ),
            audit_id,
        )
        created += was_created
    return created


def main() -> None:
    with transaction() as session:
        result = seed_demo_data(session)
        user_count = session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.id.in_((result.patient_id, result.clinician_id)))
        )
        if user_count != 2:
            raise RuntimeError("Demo users were not persisted")
    print(
        f"Seeded GaitMate fictional demo data: {result.created_rows} new rows; "
        f"patient={PATIENT_EMAIL}; clinician={CLINICIAN_EMAIL}"
    )


if __name__ == "__main__":
    main()
