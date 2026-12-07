"""The workflow: legal paths, illegal transitions, who may do what, guards and versions."""

from datetime import timedelta

import pytest

from apps.audit import services
from apps.audit.models import FindingHistory, FindingState
from apps.audit.selectors import tenant_today
from apps.audit.state_machine import ALLOWED_EDGES, TRANSITIONS
from apps.audit.tests.helpers import go
from apps.core.errors import (
    ConcurrencyConflict,
    GuardFailed,
    InvalidTransition,
    PreconditionRequired,
    TransitionForbidden,
    ValidationFailed,
)

S = FindingState


def test_transition_table_matches_the_brief():
    assert {
        (S.DRAFT, S.OPEN),
        (S.OPEN, S.MANAGEMENT_RESPONSE),
        (S.MANAGEMENT_RESPONSE, S.ACTION_IN_PROGRESS),
        (S.ACTION_IN_PROGRESS, S.VERIFIED),
        (S.VERIFIED, S.CLOSED),
        (S.VERIFIED, S.OPEN),
    } == ALLOWED_EDGES
    assert {t.action for t in TRANSITIONS if t.requires_reason} == {"reopen"}


def test_full_lifecycle_records_history_in_order(world, make_finding, advance):
    finding = advance(make_finding(), S.CLOSED)
    transitions = list(
        FindingHistory.objects.filter(finding=finding, event_type="transition").values_list("from_state", "to_state")
    )
    assert transitions == [
        (S.DRAFT, S.OPEN),
        (S.OPEN, S.MANAGEMENT_RESPONSE),
        (S.MANAGEMENT_RESPONSE, S.ACTION_IN_PROGRESS),
        (S.ACTION_IN_PROGRESS, S.VERIFIED),
        (S.VERIFIED, S.CLOSED),
    ]
    sequences = list(finding.history.values_list("sequence", flat=True))
    assert sequences == list(range(1, len(sequences) + 1))


@pytest.mark.parametrize(
    "state, action",
    [
        (S.DRAFT, "verify"),
        (S.DRAFT, "close"),
        (S.OPEN, "start_actions"),
        (S.OPEN, "reopen"),
        (S.MANAGEMENT_RESPONSE, "verify"),
        (S.ACTION_IN_PROGRESS, "close"),
        (S.ACTION_IN_PROGRESS, "reopen"),
    ],
)
def test_illegal_transitions_are_rejected(world, make_finding, advance, state, action):
    finding = advance(make_finding(), state, complete_actions=False)
    # Use someone who IS allowed to perform the action, so only the current state can block it.
    permitted = {
        "open": "auditor",
        "request_response": "admin",
        "start_actions": "head",
        "verify": "auditor2",
        "close": "admin",
        "reopen": "auditor",
    }
    actor = getattr(world, permitted[action])
    with pytest.raises(InvalidTransition):
        go(finding, actor, action, reason="x")
    finding.refresh_from_db()
    assert finding.state == state


def test_closed_is_terminal(world, make_finding, advance):
    finding = advance(make_finding(), S.CLOSED)
    for t in TRANSITIONS:
        with pytest.raises((InvalidTransition, TransitionForbidden)):
            go(finding, world.admin, t.action, reason="x")


@pytest.mark.parametrize(
    "state, action, actor_name",
    [
        (S.DRAFT, "open", "head"),  # needs audit.create_finding
        (S.DRAFT, "open", "superadmin"),  # tenant super admin has no module rights
        (S.OPEN, "request_response", "auditor"),  # audit admin only
        (S.MANAGEMENT_RESPONSE, "start_actions", "auditor"),  # finding owner only
        (S.MANAGEMENT_RESPONSE, "start_actions", "admin"),  # ...even the audit admin
        (S.VERIFIED, "close", "auditor"),  # audit admin only
        (S.VERIFIED, "reopen", "head"),  # auditor only
    ],
)
def test_permission_is_checked_per_transition(world, make_finding, advance, state, action, actor_name):
    finding = advance(make_finding(), state, complete_actions=True)
    if state == S.MANAGEMENT_RESPONSE:
        services.add_corrective_action(
            finding_id=finding.pk,
            actor=world.head,
            title="a",
            description="",
            owner=world.officer,
            due_date=tenant_today(world.apex) + timedelta(days=5),
        )
    with pytest.raises(TransitionForbidden):
        go(finding, getattr(world, actor_name), action, reason="because")


def test_owner_cannot_verify_their_own_finding_even_with_auditor_rights(world, make_finding, advance):
    """Segregation of duties."""
    from django.contrib.auth.models import Group

    world.head.groups.add(Group.objects.get(name="Auditor"))
    head = type(world.head).objects.get(pk=world.head.pk)
    finding = advance(make_finding(), S.ACTION_IN_PROGRESS)
    for action in finding.corrective_actions.all():
        services.complete_corrective_action(action_id=action.pk, actor=world.officer, completion_note="done")
    with pytest.raises(TransitionForbidden):
        go(finding, head, "verify")


def test_verify_requires_every_corrective_action_complete(world, make_finding, advance):
    finding = advance(make_finding(), S.ACTION_IN_PROGRESS)
    with pytest.raises(GuardFailed) as exc:
        go(finding, world.auditor, "verify")
    assert "still open" in exc.value.details["blocked_by"][0]

    for action in finding.corrective_actions.all():
        services.complete_corrective_action(action_id=action.pk, actor=world.officer, completion_note="done")
    assert go(finding, world.auditor, "verify").state == S.VERIFIED


def test_start_actions_requires_an_open_corrective_action(world, make_finding, advance):
    finding = advance(make_finding(), S.MANAGEMENT_RESPONSE)
    with pytest.raises(GuardFailed):
        go(finding, world.head, "start_actions")


def test_reopen_requires_a_reason_and_records_it(world, make_finding, advance):
    finding = advance(make_finding(), S.VERIFIED)
    with pytest.raises(ValidationFailed):
        go(finding, world.auditor, "reopen", reason="   ")
    reopened = go(finding, world.auditor, "reopen", reason="Re-test failed for 3 samples")
    assert reopened.state == S.OPEN
    last = finding.history.order_by("-sequence").first()
    assert (last.from_state, last.to_state, last.reason) == (S.VERIFIED, S.OPEN, "Re-test failed for 3 samples")


def test_reopened_finding_needs_a_new_open_action_before_work_restarts(world, make_finding, advance):
    finding = advance(make_finding(), S.VERIFIED)
    go(finding, world.auditor, "reopen", reason="not effective")
    go(finding, world.admin, "request_response")
    with pytest.raises(GuardFailed):  # old actions are all completed
        go(finding, world.head, "start_actions")


def test_version_is_mandatory_and_must_match(world, make_finding):
    finding = make_finding()
    with pytest.raises(PreconditionRequired):
        services.transition_finding(finding_id=finding.pk, actor=world.auditor, action="open", expected_version=None)
    with pytest.raises(ConcurrencyConflict) as exc:
        services.transition_finding(
            finding_id=finding.pk, actor=world.auditor, action="open", expected_version=finding.version + 5
        )
    assert exc.value.details["current_version"] == finding.version


def test_every_change_bumps_the_version(world, make_finding, advance):
    finding = advance(make_finding(), S.MANAGEMENT_RESPONSE)
    before = finding.version
    services.add_corrective_action(
        finding_id=finding.pk,
        actor=world.head,
        title="a",
        description="",
        owner=world.officer,
        due_date=tenant_today(world.apex),
    )
    finding.refresh_from_db()
    assert finding.version == before + 1
