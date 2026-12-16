"""plan concurrency and event lifecycle

Revision ID: 0d0e904ccae5
Revises: 667956645732
Create Date: 2026-12-15 20:09:09.923960
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

revision: str = "0d0e904ccae5"
down_revision: str | Sequence[str] | None = "667956645732"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ALL_TABLES = (
    "users",
    "patient_profiles",
    "clinician_profiles",
    "care_relationships",
    "sensor_sources",
    "recording_sessions",
    "sensor_readings",
    "derived_metrics",
    "rehab_plans",
    "rehab_plan_versions",
    "exercise_library_items",
    "plan_exercises",
    "exercise_assignments",
    "exercise_logs",
    "conversations",
    "messages",
    "threshold_policies",
    "monitoring_events",
    "notifications",
    "audit_events",
)
MUTABLE_TABLES = (
    "users",
    "patient_profiles",
    "clinician_profiles",
    "care_relationships",
    "sensor_sources",
    "rehab_plans",
    "exercise_library_items",
    "monitoring_events",
)
STATE_CHECK = (
    "(status = 'open' AND acknowledged_at IS NULL AND resolved_at IS NULL "
    "AND acknowledged_by_clinician_id IS NULL AND resolved_by_clinician_id IS NULL) OR "
    "(status = 'acknowledged' AND acknowledged_at IS NOT NULL AND resolved_at IS NULL "
    "AND acknowledged_by_clinician_id IS NOT NULL AND resolved_by_clinician_id IS NULL) OR "
    "(status = 'resolved' AND acknowledged_at IS NOT NULL AND resolved_at IS NOT NULL "
    "AND acknowledged_by_clinician_id IS NOT NULL AND resolved_by_clinician_id IS NOT NULL)"
)


def upgrade() -> None:
    if not context.is_offline_mode():
        existing_transitions = op.get_bind().scalar(
            sa.text("SELECT count(*) FROM monitoring_events WHERE status <> 'open'")
        )
        if existing_transitions:
            raise RuntimeError(
                "Existing acknowledged or resolved events need an explicit actor and timestamp "
                "migration before upgrading"
            )

    with op.batch_alter_table("rehab_plans") as batch:
        batch.add_column(sa.Column("row_version", sa.Integer(), server_default="1", nullable=False))
        batch.create_check_constraint("row_version_positive", "row_version >= 1")

    with op.batch_alter_table("monitoring_events") as batch:
        batch.add_column(sa.Column("row_version", sa.Integer(), server_default="1", nullable=False))
        batch.add_column(sa.Column("acknowledged_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("acknowledged_by_clinician_id", sa.Uuid()))
        batch.add_column(sa.Column("resolved_at", sa.DateTime(timezone=True)))
        batch.add_column(sa.Column("resolved_by_clinician_id", sa.Uuid()))
        batch.create_foreign_key(
            "fk_monitoring_events_ack_clinician",
            "clinician_profiles",
            ["acknowledged_by_clinician_id"],
            ["user_id"],
            ondelete="RESTRICT",
        )
        batch.create_foreign_key(
            "fk_monitoring_events_resolve_clinician",
            "clinician_profiles",
            ["resolved_by_clinician_id"],
            ["user_id"],
            ondelete="RESTRICT",
        )
        batch.create_check_constraint("row_version_positive", "row_version >= 1")
        batch.create_check_constraint("state_timestamps_consistent", STATE_CHECK)
        batch.create_check_constraint(
            "resolution_after_ack",
            "resolved_at IS NULL OR resolved_at >= acknowledged_at",
        )

    if op.get_bind().dialect.name == "postgresql":
        _install_postgres_guards()
    elif op.get_bind().dialect.name == "sqlite":
        _install_sqlite_guards()


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        _drop_postgres_guards()
    elif op.get_bind().dialect.name == "sqlite":
        _drop_sqlite_guards()

    with op.batch_alter_table("monitoring_events") as batch:
        batch.drop_constraint(op.f("ck_monitoring_events_resolution_after_ack"), type_="check")
        batch.drop_constraint(
            op.f("ck_monitoring_events_state_timestamps_consistent"), type_="check"
        )
        batch.drop_constraint(op.f("ck_monitoring_events_row_version_positive"), type_="check")
        batch.drop_constraint("fk_monitoring_events_resolve_clinician", type_="foreignkey")
        batch.drop_constraint(
            "fk_monitoring_events_ack_clinician",
            type_="foreignkey",
        )
        batch.drop_column("resolved_by_clinician_id")
        batch.drop_column("resolved_at")
        batch.drop_column("acknowledged_by_clinician_id")
        batch.drop_column("acknowledged_at")
        batch.drop_column("row_version")

    with op.batch_alter_table("rehab_plans") as batch:
        batch.drop_constraint(op.f("ck_rehab_plans_row_version_positive"), type_="check")
        batch.drop_column("row_version")


def _install_postgres_guards() -> None:
    op.execute("""
        CREATE FUNCTION gaitmate_manage_created_at() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.created_at = clock_timestamp();
            ELSE
                NEW.created_at = OLD.created_at;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    for table in ALL_TABLES:
        op.execute(
            f"CREATE TRIGGER trg_80_created_at BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION gaitmate_manage_created_at()"
        )
    op.execute("""
        CREATE FUNCTION gaitmate_manage_updated_at() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.updated_at = NEW.created_at;
            ELSE
                NEW.updated_at = clock_timestamp();
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    for table in MUTABLE_TABLES:
        op.execute(
            f"CREATE TRIGGER trg_90_updated_at BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION gaitmate_manage_updated_at()"
        )

    op.execute("""
        CREATE FUNCTION gaitmate_enforce_version_step() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                NEW.row_version = 1;
                RETURN NEW;
            END IF;
            IF NEW.row_version <> OLD.row_version + 1 THEN
                RAISE EXCEPTION 'row_version must advance by one';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    for table in ("rehab_plans", "monitoring_events"):
        op.execute(
            f"CREATE TRIGGER trg_10_version_step BEFORE INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION gaitmate_enforce_version_step()"
        )

    op.execute("""
        CREATE FUNCTION gaitmate_event_transition() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'open' THEN
                    RAISE EXCEPTION 'new monitoring events must be open';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.status = OLD.status THEN
                IF NEW.acknowledged_at IS DISTINCT FROM OLD.acknowledged_at
                   OR NEW.acknowledged_by_clinician_id
                      IS DISTINCT FROM OLD.acknowledged_by_clinician_id
                   OR NEW.resolved_at IS DISTINCT FROM OLD.resolved_at
                   OR NEW.resolved_by_clinician_id
                      IS DISTINCT FROM OLD.resolved_by_clinician_id THEN
                    RAISE EXCEPTION 'event transition metadata cannot change without a transition';
                END IF;
            ELSIF OLD.status = 'open' AND NEW.status = 'acknowledged' THEN
                IF NEW.acknowledged_by_clinician_id IS NULL THEN
                    RAISE EXCEPTION 'acknowledgement requires a clinician';
                END IF;
                NEW.acknowledged_at = clock_timestamp();
                NEW.resolved_at = NULL;
                NEW.resolved_by_clinician_id = NULL;
            ELSIF OLD.status = 'acknowledged' AND NEW.status = 'resolved' THEN
                IF NEW.resolved_by_clinician_id IS NULL
                   OR NEW.acknowledged_at IS DISTINCT FROM OLD.acknowledged_at
                   OR NEW.acknowledged_by_clinician_id
                      IS DISTINCT FROM OLD.acknowledged_by_clinician_id THEN
                    RAISE EXCEPTION 'resolution requires a clinician and preserved acknowledgement';
                END IF;
                NEW.resolved_at = clock_timestamp();
            ELSE
                RAISE EXCEPTION 'invalid monitoring event transition';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_20_event_transition BEFORE INSERT OR UPDATE ON monitoring_events
        FOR EACH ROW EXECUTE FUNCTION gaitmate_event_transition()
    """)


def _drop_postgres_guards() -> None:
    op.execute("DROP TRIGGER trg_20_event_transition ON monitoring_events")
    op.execute("DROP FUNCTION gaitmate_event_transition()")
    for table in ("rehab_plans", "monitoring_events"):
        op.execute(f"DROP TRIGGER trg_10_version_step ON {table}")
    op.execute("DROP FUNCTION gaitmate_enforce_version_step()")
    for table in MUTABLE_TABLES:
        op.execute(f"DROP TRIGGER trg_90_updated_at ON {table}")
    op.execute("DROP FUNCTION gaitmate_manage_updated_at()")
    for table in ALL_TABLES:
        op.execute(f"DROP TRIGGER trg_80_created_at ON {table}")
    op.execute("DROP FUNCTION gaitmate_manage_created_at()")


def _install_sqlite_guards() -> None:
    for table in ALL_TABLES:
        op.execute(f"""
            CREATE TRIGGER trg_created_at_immutable_{table} BEFORE UPDATE ON {table}
            WHEN NEW.created_at IS NOT OLD.created_at
            BEGIN SELECT RAISE(ABORT, 'created_at is immutable'); END
        """)
    for table in ("rehab_plans", "monitoring_events"):
        op.execute(f"""
            CREATE TRIGGER trg_initial_version_{table} BEFORE INSERT ON {table}
            WHEN NEW.row_version <> 1
            BEGIN SELECT RAISE(ABORT, 'row_version must start at one'); END
        """)
        op.execute(f"""
            CREATE TRIGGER trg_version_step_{table} BEFORE UPDATE ON {table}
            WHEN NEW.row_version <> OLD.row_version + 1
            BEGIN SELECT RAISE(ABORT, 'row_version must advance by one'); END
        """)
    op.execute("""
        CREATE TRIGGER trg_event_initial_open BEFORE INSERT ON monitoring_events
        WHEN NEW.status <> 'open'
        BEGIN SELECT RAISE(ABORT, 'new monitoring events must be open'); END
    """)
    op.execute("""
        CREATE TRIGGER trg_event_transition BEFORE UPDATE ON monitoring_events
        WHEN NOT (
            NEW.status = OLD.status OR
            (OLD.status = 'open' AND NEW.status = 'acknowledged') OR
            (OLD.status = 'acknowledged' AND NEW.status = 'resolved')
        )
        BEGIN SELECT RAISE(ABORT, 'invalid monitoring event transition'); END
    """)
    op.execute("""
        CREATE TRIGGER trg_event_metadata BEFORE UPDATE ON monitoring_events
        WHEN (
            NEW.status = OLD.status AND (
                NEW.acknowledged_at IS NOT OLD.acknowledged_at OR
                NEW.acknowledged_by_clinician_id IS NOT OLD.acknowledged_by_clinician_id OR
                NEW.resolved_at IS NOT OLD.resolved_at OR
                NEW.resolved_by_clinician_id IS NOT OLD.resolved_by_clinician_id
            )
        ) OR (
            OLD.status = 'acknowledged' AND NEW.status = 'resolved' AND (
                NEW.acknowledged_at IS NOT OLD.acknowledged_at OR
                NEW.acknowledged_by_clinician_id IS NOT OLD.acknowledged_by_clinician_id
            )
        )
        BEGIN SELECT RAISE(ABORT, 'event transition metadata cannot change'); END
    """)


def _drop_sqlite_guards() -> None:
    op.execute("DROP TRIGGER trg_event_metadata")
    op.execute("DROP TRIGGER trg_event_transition")
    op.execute("DROP TRIGGER trg_event_initial_open")
    for table in ("rehab_plans", "monitoring_events"):
        op.execute(f"DROP TRIGGER trg_initial_version_{table}")
        op.execute(f"DROP TRIGGER trg_version_step_{table}")
    for table in ALL_TABLES:
        op.execute(f"DROP TRIGGER trg_created_at_immutable_{table}")
