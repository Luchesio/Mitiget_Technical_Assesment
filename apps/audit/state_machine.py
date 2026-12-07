"""The finding workflow as data: one table is the single source of truth.

    From                 To                   Who may do it
    -------------------  -------------------  -------------------------------------------
    draft                open                 Auditor with audit.create_finding
    open                 management_response  Audit admin
    management_response  action_in_progress   Finding owner (audited department's head)
    action_in_progress   verified             Auditor, only when every action is complete
    verified             closed               Audit admin
    verified             open (reopened)      Auditor, with a mandatory reason

The same table is mirrored in a PostgreSQL trigger (migration 0002); a test checks the two
never drift apart (``test_database_trigger_matches_transition_table``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from apps.audit.models import CorrectiveAction, FindingState
from apps.audit.policies import (
    IS_AUDIT_ADMIN,
    IS_FINDING_OWNER,
    AllOf,
    HasPermission,
    Not,
    Policy,
)

if TYPE_CHECKING:  # pragma: no cover
    from apps.audit.models import Finding


# --------------------------------------------------------------------------- #
# Guards: business preconditions evaluated against the *locked* finding
# --------------------------------------------------------------------------- #
class Guard:
    code: str = "guard"

    def check(self, finding: Finding) -> str | None:
        """Return ``None`` if satisfied, otherwise a human readable reason."""
        raise NotImplementedError  # pragma: no cover


def _action_counts(finding: Finding) -> tuple[int, int]:
    """(total, open) corrective actions – uses annotations when the queryset has them."""
    total = getattr(finding, "actions_total", None)
    open_ = getattr(finding, "actions_open", None)
    if total is None or open_ is None:
        qs = CorrectiveAction.objects.filter(finding_id=finding.pk)
        total = qs.count()
        open_ = qs.filter(status=CorrectiveAction.Status.OPEN).count()
    return total, open_


class HasOpenCorrectiveAction(Guard):
    code = "no_open_corrective_actions"

    def check(self, finding):
        _, open_ = _action_counts(finding)
        if open_ == 0:
            return "Management must propose at least one open corrective action before work starts."
        return None


class AllCorrectiveActionsComplete(Guard):
    code = "corrective_actions_incomplete"

    def check(self, finding):
        total, open_ = _action_counts(finding)
        if total == 0:
            return "A finding cannot be verified without any corrective actions."
        if open_:
            return f"{open_} of {total} corrective action(s) are still open."
        return None


# --------------------------------------------------------------------------- #
# Transitions
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Transition:
    action: str
    source: str
    target: str
    policy: Policy
    description: str
    guards: tuple[Guard, ...] = field(default_factory=tuple)
    requires_reason: bool = False


TRANSITIONS: tuple[Transition, ...] = (
    Transition(
        action="open",
        source=FindingState.DRAFT,
        target=FindingState.OPEN,
        policy=HasPermission("audit.create_finding"),
        description="Auditor publishes the draft finding.",
    ),
    Transition(
        action="request_response",
        source=FindingState.OPEN,
        target=FindingState.MANAGEMENT_RESPONSE,
        policy=IS_AUDIT_ADMIN,
        description="Audit admin sends the finding to management for a response.",
    ),
    Transition(
        action="start_actions",
        source=FindingState.MANAGEMENT_RESPONSE,
        target=FindingState.ACTION_IN_PROGRESS,
        policy=IS_FINDING_OWNER,
        guards=(HasOpenCorrectiveAction(),),
        description="Finding owner accepts and starts the corrective actions.",
    ),
    Transition(
        action="verify",
        source=FindingState.ACTION_IN_PROGRESS,
        target=FindingState.VERIFIED,
        # Segregation of duties: the owner who fixed the issue cannot also verify it.
        policy=AllOf((HasPermission("audit.verify_finding"), Not(IS_FINDING_OWNER))),
        guards=(AllCorrectiveActionsComplete(),),
        description="Auditor confirms every corrective action is complete and effective.",
    ),
    Transition(
        action="close",
        source=FindingState.VERIFIED,
        target=FindingState.CLOSED,
        policy=IS_AUDIT_ADMIN,
        description="Audit admin closes the verified finding.",
    ),
    Transition(
        action="reopen",
        source=FindingState.VERIFIED,
        target=FindingState.OPEN,
        policy=HasPermission("audit.reopen_finding"),
        requires_reason=True,
        description="Auditor reopens a verified finding (reason is mandatory).",
    ),
)

TRANSITIONS_BY_ACTION: dict[str, Transition] = {t.action: t for t in TRANSITIONS}
ALLOWED_EDGES: frozenset[tuple[str, str]] = frozenset((t.source, t.target) for t in TRANSITIONS)
ACTION_NAMES: tuple[str, ...] = tuple(TRANSITIONS_BY_ACTION)


def get_transition(action: str) -> Transition | None:
    return TRANSITIONS_BY_ACTION.get(action)


def available_actions(user, finding: Finding) -> list[dict]:
    """What can *this user* do with *this finding* right now? (drives UI buttons)."""
    result = []
    for t in TRANSITIONS:
        if t.source != finding.state or not t.policy.allows(user, finding):
            continue
        blocked_by = [reason for g in t.guards if (reason := g.check(finding))]
        result.append(
            {
                "action": t.action,
                "target_state": t.target,
                "reason_required": t.requires_reason,
                "enabled": not blocked_by,
                "blocked_by": blocked_by,
            }
        )
    return result
