from typing import Literal
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from gaitmate_api.db.models import MonitoringEvent, RehabPlan, ThresholdPolicy

PlanStatus = Literal["draft", "active", "archived"]
EventTarget = Literal["acknowledged", "resolved"]


class VersionConflictError(Exception):
    """The caller's row version no longer matches the stored row."""


class InvalidTransitionError(ValueError):
    """The requested event state does not follow the allowed sequence."""


def update_rehab_plan(
    session: Session,
    plan_id: UUID,
    expected_version: int,
    *,
    title: str | None = None,
    status: PlanStatus | None = None,
) -> RehabPlan:
    plan = session.get(RehabPlan, plan_id)
    if plan is None:
        raise LookupError("Rehabilitation plan not found")
    if plan.row_version != expected_version:
        raise VersionConflictError("Rehabilitation plan changed; reload before editing")
    if title is not None:
        plan.title = title
    if status is not None:
        plan.status = status
    if title is None and status is None:
        return plan
    try:
        session.flush()
    except StaleDataError as exc:
        raise VersionConflictError("Rehabilitation plan changed; reload before editing") from exc
    session.refresh(plan)
    return plan


def transition_monitoring_event(
    session: Session,
    event_id: UUID,
    expected_version: int,
    target: EventTarget,
    clinician_id: UUID,
) -> MonitoringEvent:
    monitoring_event = session.get(MonitoringEvent, event_id)
    if monitoring_event is None:
        raise LookupError("Monitoring event not found")
    if monitoring_event.row_version != expected_version:
        raise VersionConflictError("Monitoring event changed; reload before editing")
    policy = session.get(ThresholdPolicy, monitoring_event.policy_id)
    if policy is None or policy.clinician_id != clinician_id:
        raise PermissionError("Clinician is not assigned to this monitoring event")

    allowed = {"open": "acknowledged", "acknowledged": "resolved"}
    if allowed.get(monitoring_event.status) != target:
        raise InvalidTransitionError(
            f"Cannot transition monitoring event from {monitoring_event.status} to {target}"
        )
    monitoring_event.status = target
    if target == "acknowledged":
        monitoring_event.acknowledged_at = func.now()
        monitoring_event.acknowledged_by_clinician_id = clinician_id
    else:
        monitoring_event.resolved_at = func.now()
        monitoring_event.resolved_by_clinician_id = clinician_id
    try:
        session.flush()
    except StaleDataError as exc:
        raise VersionConflictError("Monitoring event changed; reload before editing") from exc
    session.refresh(monitoring_event)
    return monitoring_event
