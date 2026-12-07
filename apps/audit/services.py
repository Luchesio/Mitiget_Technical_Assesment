"""Write-side business logic for the audit workflow.

Every write follows the same recipe, inside ONE database transaction:

1. ``SELECT ... FOR UPDATE`` the finding row (the aggregate root) – concurrent requests on
   the same finding queue up here instead of interleaving.
2. Compare the client's ``expected_version`` with the row's ``version`` – if somebody else
   committed first, the client acted on stale data → ``409 concurrent_modification``.
3. Check the transition table, the user's permission for *this* transition, and guards.
4. ``UPDATE ... SET version = version + 1 WHERE id = ? AND version = ?`` – optimistic lock
   as a second safety net (it holds even for code that forgets step 1).
5. Append a hash-chained history row.

If anything fails, the whole transaction rolls back: there is never a state change without
its history entry, or a history entry without its state change.

FastAPI comparison: this is the "service"/"crud" module you would call from a route;
views stay thin and only translate HTTP <-> Python.
"""

from __future__ import annotations

import logging
from datetime import date

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from apps.audit.history import append_history
from apps.audit.models import CorrectiveAction, Finding, FindingHistory, FindingState
from apps.audit.policies import CAN_MANAGE_ACTIONS, IS_AUDITOR, IS_FINDING_OWNER, AnyOf, IsActionOwner
from apps.audit.state_machine import ACTION_NAMES, get_transition
from apps.core.errors import (
    ConcurrencyConflict,
    Forbidden,
    GuardFailed,
    InvalidTransition,
    NotFound,
    PreconditionRequired,
    TransitionForbidden,
    ValidationFailed,
)
from apps.tenancy.models import OrgNode

logger = logging.getLogger(__name__)

EDITABLE_FINDING_FIELDS = ("title", "description", "severity", "department")
EDITABLE_FINDING_STATES = (FindingState.DRAFT, FindingState.OPEN)
ACTION_MUTABLE_STATES = (FindingState.MANAGEMENT_RESPONSE, FindingState.ACTION_IN_PROGRESS)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _lock_finding(finding_id, tenant_id) -> Finding:
    """Lock the finding row for the rest of the transaction.

    ``lock_timeout`` bounds how long we wait behind another request (→ 409 resource_busy)
    so a stuck transaction can never pile up web workers.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('lock_timeout', %s, true)", [settings.TRANSITION_LOCK_TIMEOUT])
    try:
        return (
            Finding.objects.select_for_update(of=("self",))
            .select_related("department", "tenant")
            .get(pk=finding_id, tenant_id=tenant_id)
        )
    except Finding.DoesNotExist:
        # Same answer for "doesn't exist" and "belongs to another tenant".
        raise NotFound("Finding not found.") from None


def _check_version(finding: Finding, expected_version: int | None) -> None:
    if expected_version is None:
        raise PreconditionRequired(
            "Send the finding's current version (body field 'version' or an If-Match header).",
            details={"current_version": finding.version},
        )
    if finding.version != expected_version:
        last = (
            FindingHistory.objects.filter(finding_id=finding.pk).select_related("actor").order_by("-sequence").first()
        )
        raise ConcurrencyConflict(
            "This finding was changed by someone else after you loaded it. Reload and try again.",
            details={
                "your_version": expected_version,
                "current_version": finding.version,
                "current_state": finding.state,
                "last_change": {
                    "by": last.actor.full_name,
                    "event": last.event_type,
                    "to_state": last.to_state,
                    "at": last.created_at.isoformat(),
                }
                if last
                else None,
            },
        )


def _bump_version(finding: Finding, expected_version: int, **fields) -> Finding:
    """Conditional UPDATE – the classic optimistic-locking statement."""
    now = timezone.now()
    updated = Finding.objects.filter(pk=finding.pk, version=expected_version).update(
        version=F("version") + 1, updated_at=now, **fields
    )
    if updated != 1:  # pragma: no cover - only reachable if a caller skipped _lock_finding
        raise ConcurrencyConflict("This finding was changed by someone else. Reload and try again.")
    finding.refresh_from_db()
    return finding


def _require_tenant_department(tenant_id, department) -> OrgNode:
    if department.tenant_id != tenant_id:
        raise NotFound("Department not found.")
    if department.node_type != OrgNode.NodeType.DEPARTMENT:
        raise ValidationFailed("Findings must be raised against a department.", details={"department": department.name})
    return department


def _require_tenant_user(tenant_id, user, field: str):
    if user.tenant_id != tenant_id or not user.is_active:
        raise ValidationFailed(f"{field} must be an active user in your organisation.", details={field: str(user.pk)})
    return user


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #
@transaction.atomic
def create_finding(*, actor, department: OrgNode, title: str, description: str, severity: str) -> Finding:
    if not IS_AUDITOR.allows(actor, None):
        raise Forbidden("Only auditors (audit.create_finding) can raise findings.")
    _require_tenant_department(actor.tenant_id, department)
    finding = Finding.objects.create(
        tenant_id=actor.tenant_id,
        department=department,
        title=title.strip(),
        description=description.strip(),
        severity=severity,
        created_by=actor,
    )
    append_history(
        finding=finding,
        actor=actor,
        event_type=FindingHistory.EventType.CREATED,
        to_state=finding.state,
        changes={"title": title, "severity": severity, "department": department.name},
    )
    logger.info("finding.created id=%s tenant=%s by=%s", finding.pk, finding.tenant_id, actor.pk)
    return finding


@transaction.atomic
def update_finding(*, finding_id, actor, expected_version: int | None, changes: dict) -> Finding:
    """Edit descriptive fields while the finding is still draft/open."""
    finding = _lock_finding(finding_id, actor.tenant_id)
    if not IS_AUDITOR.allows(actor, finding):
        raise Forbidden("Only auditors can edit findings.")
    _check_version(finding, expected_version)
    if finding.state not in EDITABLE_FINDING_STATES:
        raise InvalidTransition(
            f"Findings can only be edited while {' or '.join(EDITABLE_FINDING_STATES)}.",
            details={"current_state": finding.state},
        )
    unknown = set(changes) - set(EDITABLE_FINDING_FIELDS)
    if unknown:
        raise ValidationFailed("These fields cannot be edited.", details={"fields": sorted(unknown)})
    if "department" in changes:
        _require_tenant_department(actor.tenant_id, changes["department"])

    diff, db_fields = {}, {}
    for name, new in changes.items():
        old = getattr(finding, name)
        if old != new:
            diff[name] = {
                "from": old.name if isinstance(old, OrgNode) else old,
                "to": new.name if isinstance(new, OrgNode) else new,
            }
            db_fields[name] = new
    if not diff:
        return finding

    finding = _bump_version(finding, expected_version, **db_fields)
    append_history(finding=finding, actor=actor, event_type=FindingHistory.EventType.UPDATED, changes=diff)
    return finding


@transaction.atomic
def transition_finding(*, finding_id, actor, action: str, expected_version: int | None, reason: str = "") -> Finding:
    """Move a finding along the workflow. The ONLY code path that changes ``Finding.state``."""
    transition = get_transition(action)
    if transition is None:
        raise ValidationFailed(f"Unknown action '{action}'.", details={"allowed_actions": list(ACTION_NAMES)})

    finding = _lock_finding(finding_id, actor.tenant_id)
    # Order matters: permission first (unauthorised users learn nothing about the record),
    # then staleness (409), then whether the transition fits the current state.
    if not transition.policy.allows(actor, finding):
        raise TransitionForbidden(
            f"You are not allowed to '{action}' this finding.",
            details={"requires": transition.policy.describe()},
        )
    _check_version(finding, expected_version)
    if finding.state != transition.source:
        raise InvalidTransition(
            f"Cannot '{action}' a finding that is '{finding.state}'. "
            f"'{action}' is only allowed from '{transition.source}'.",
            details={"current_state": finding.state, "required_state": transition.source},
        )
    reason = (reason or "").strip()
    if transition.requires_reason and not reason:
        raise ValidationFailed(
            f"A reason is required to '{action}' a finding.", details={"reason": ["This field is required."]}
        )
    failures = [msg for guard in transition.guards if (msg := guard.check(finding))]
    if failures:
        raise GuardFailed(f"Cannot '{action}' yet.", details={"blocked_by": failures})

    from_state = finding.state
    finding = _bump_version(finding, expected_version, state=transition.target, state_changed_at=timezone.now())
    append_history(
        finding=finding,
        actor=actor,
        event_type=FindingHistory.EventType.TRANSITION,
        from_state=from_state,
        to_state=transition.target,
        reason=reason,
        changes={"action": action},
    )
    logger.info(
        "finding.transition id=%s %s->%s action=%s by=%s", finding.pk, from_state, transition.target, action, actor.pk
    )
    return finding


# --------------------------------------------------------------------------- #
# Corrective actions (always changed through their finding)
# --------------------------------------------------------------------------- #
@transaction.atomic
def add_corrective_action(
    *, finding_id, actor, title: str, description: str, owner, due_date: date
) -> CorrectiveAction:
    finding = _lock_finding(finding_id, actor.tenant_id)
    if not CAN_MANAGE_ACTIONS.allows(actor, finding):
        raise Forbidden(
            "Only the finding owner or an audit admin can add corrective actions.",
            details={"requires": CAN_MANAGE_ACTIONS.describe()},
        )
    if finding.state not in ACTION_MUTABLE_STATES:
        raise InvalidTransition(
            "Corrective actions can only be added during management response or while actions are in progress.",
            details={"current_state": finding.state},
        )
    _require_tenant_user(finding.tenant_id, owner, "owner")
    action = CorrectiveAction.objects.create(
        tenant_id=finding.tenant_id,
        finding=finding,
        title=title.strip(),
        description=description.strip(),
        owner=owner,
        due_date=due_date,
        created_by=actor,
    )
    _bump_version(finding, finding.version)
    append_history(
        finding=finding,
        actor=actor,
        event_type=FindingHistory.EventType.ACTION_ADDED,
        changes={"action_id": action.pk, "title": action.title, "owner": owner.full_name, "due_date": due_date},
    )
    return action


def _lock_action(action_id, tenant_id) -> tuple[CorrectiveAction, Finding]:
    try:
        finding_id = (
            CorrectiveAction.objects.for_tenant(tenant_id).values_list("finding_id", flat=True).get(pk=action_id)
        )
    except CorrectiveAction.DoesNotExist:
        raise NotFound("Corrective action not found.") from None
    finding = _lock_finding(finding_id, tenant_id)  # lock the aggregate root first
    action = CorrectiveAction.objects.select_for_update().select_related("owner").get(pk=action_id)
    return action, finding


@transaction.atomic
def update_corrective_action(*, action_id, actor, changes: dict, reason: str = "") -> CorrectiveAction:
    action, finding = _lock_action(action_id, actor.tenant_id)
    if not CAN_MANAGE_ACTIONS.allows(actor, finding):
        raise Forbidden("Only the finding owner or an audit admin can change corrective actions.")
    if action.status == CorrectiveAction.Status.COMPLETED:
        raise InvalidTransition("Completed corrective actions are immutable.")
    if finding.state not in ACTION_MUTABLE_STATES:
        raise InvalidTransition(
            "The finding is not accepting corrective action changes.", details={"current_state": finding.state}
        )
    if "owner" in changes:
        _require_tenant_user(finding.tenant_id, changes["owner"], "owner")
    reason = (reason or "").strip()
    if "due_date" in changes and changes["due_date"] != action.due_date and not reason:
        # Moving deadlines is a classic audit red flag – always ask why.
        raise ValidationFailed(
            "A reason is required when changing a due date.", details={"reason": ["This field is required."]}
        )

    diff = {}
    for name, new in changes.items():
        old = getattr(action, name)
        if old != new:
            diff[name] = {"from": getattr(old, "full_name", old), "to": getattr(new, "full_name", new)}
            setattr(action, name, new)
    if not diff:
        return action
    action.save()
    _bump_version(finding, finding.version)
    append_history(
        finding=finding,
        actor=actor,
        event_type=FindingHistory.EventType.ACTION_UPDATED,
        reason=reason,
        changes={"action_id": action.pk, **diff},
    )
    return action


@transaction.atomic
def complete_corrective_action(*, action_id, actor, completion_note: str) -> CorrectiveAction:
    action, finding = _lock_action(action_id, actor.tenant_id)
    policy = AnyOf((IsActionOwner(action.owner_id), IS_FINDING_OWNER))
    if not policy.allows(actor, finding):
        raise Forbidden(
            "Only the action owner or the finding owner can complete this action.",
            details={"requires": policy.describe()},
        )
    if finding.state != FindingState.ACTION_IN_PROGRESS:
        raise InvalidTransition(
            "Actions can only be completed while the finding is 'action_in_progress'.",
            details={"current_state": finding.state},
        )
    if action.status == CorrectiveAction.Status.COMPLETED:
        raise InvalidTransition("This corrective action is already completed.")
    if not (completion_note or "").strip():
        raise ValidationFailed(
            "Describe the evidence of completion.", details={"completion_note": ["This field is required."]}
        )

    action.status = CorrectiveAction.Status.COMPLETED
    action.completed_at = timezone.now()
    action.completed_by = actor
    action.completion_note = completion_note.strip()
    action.save()
    _bump_version(finding, finding.version)
    append_history(
        finding=finding,
        actor=actor,
        event_type=FindingHistory.EventType.ACTION_COMPLETED,
        changes={"action_id": action.pk, "title": action.title, "completion_note": action.completion_note},
    )
    return action
