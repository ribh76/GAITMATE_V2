"""add ankle profile fields

Revision ID: 5b31db49b6a8
Revises: 0d0e904ccae5
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b31db49b6a8"
down_revision: str | Sequence[str] | None = "0d0e904ccae5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("patient_profiles") as batch:
        batch.add_column(sa.Column("affected_side", sa.String(length=16)))
        batch.add_column(sa.Column("rehabilitation_started_on", sa.Date()))
        batch.add_column(sa.Column("limitations", sa.String(length=500)))
        batch.add_column(sa.Column("rehabilitation_goals", sa.String(length=500)))
        batch.create_check_constraint(
            "affected_side_allowed",
            "affected_side IS NULL OR affected_side IN ('left', 'right', 'bilateral')",
        )
    _restore_sqlite_created_at_guard()


def downgrade() -> None:
    with op.batch_alter_table("patient_profiles") as batch:
        batch.drop_constraint(op.f("ck_patient_profiles_affected_side_allowed"), type_="check")
        batch.drop_column("rehabilitation_goals")
        batch.drop_column("limitations")
        batch.drop_column("rehabilitation_started_on")
        batch.drop_column("affected_side")
    _restore_sqlite_created_at_guard()


def _restore_sqlite_created_at_guard() -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    op.execute("""
        CREATE TRIGGER trg_created_at_immutable_patient_profiles
        BEFORE UPDATE ON patient_profiles
        WHEN NEW.created_at IS NOT OLD.created_at
        BEGIN SELECT RAISE(ABORT, 'created_at is immutable'); END
    """)
