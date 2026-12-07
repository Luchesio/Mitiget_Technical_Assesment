"""Overdue logic must use the tenant's calendar (Lagos, UTC+1), not the server's (UTC)."""

from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth.models import Group

from apps.accounts.models import User
from apps.audit import services
from apps.audit.models import CorrectiveAction, FindingState
from apps.audit.roles import AUDIT_ADMIN
from apps.audit.selectors import dashboard, overdue_corrective_actions, tenant_today
from apps.audit.tests.helpers import go

DUE = date(2026, 12, 6)


@pytest.fixture
def action_due_6_dec(world, make_finding, advance):
    finding = advance(make_finding(), FindingState.MANAGEMENT_RESPONSE)
    return services.add_corrective_action(
        finding_id=finding.pk, actor=world.head, title="Fix", description="", owner=world.officer, due_date=DUE
    )


def _overdue_ids(world, as_of):
    return set(overdue_corrective_actions(tenant=world.apex, as_of=as_of).values_list("id", flat=True))


@pytest.mark.parametrize(
    "as_of_utc, expected_overdue",
    [
        (datetime(2026, 12, 6, 12, 0, tzinfo=UTC), False),  # due day, midday
        (datetime(2026, 12, 6, 22, 59, tzinfo=UTC), False),  # 23:59 in Lagos – still the due day
        (datetime(2026, 12, 6, 23, 0, tzinfo=UTC), True),  # 00:00 on 7 Dec in Lagos – overdue
        (datetime(2026, 12, 6, 23, 30, tzinfo=UTC), True),  # still 6 Dec in UTC, 7 Dec in Lagos
        (datetime(2026, 12, 7, 9, 0, tzinfo=UTC), True),
    ],
)
def test_overdue_uses_lagos_calendar(world, action_due_6_dec, as_of_utc, expected_overdue):
    assert (action_due_6_dec.pk in _overdue_ids(world, as_of_utc)) is expected_overdue


def test_naive_utc_comparison_would_be_wrong(world, action_due_6_dec):
    """The bug we avoid: comparing with the server's UTC date misses this action."""
    as_of = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)
    naive_utc_overdue = CorrectiveAction.objects.filter(status="open", due_date__lt=as_of.date())
    assert action_due_6_dec.pk not in set(naive_utc_overdue.values_list("id", flat=True))  # wrong answer
    assert action_due_6_dec.pk in _overdue_ids(world, as_of)  # right answer


def test_each_tenant_uses_its_own_time_zone(world, make_finding, advance):
    """At 23:30 UTC it is already tomorrow in Lagos but still today in London (winter, UTC+0)."""
    beta_finding = services.create_finding(
        actor=world.beta_auditor, department=world.beta_dept, title="t", description="d", severity="low"
    )
    beta_admin = User.objects.create_user(username="betaadmin", password="pw", tenant=world.beta)
    beta_admin.groups.add(Group.objects.get(name=AUDIT_ADMIN))
    beta_admin = User.objects.get(pk=beta_admin.pk)
    go(beta_finding, world.beta_auditor, "open")
    go(beta_finding, beta_admin, "request_response")
    beta_action = services.add_corrective_action(
        finding_id=beta_finding.pk,
        actor=world.beta_head,
        title="x",
        description="",
        owner=world.beta_head,
        due_date=DUE,
    )
    apex_finding = advance(make_finding(), FindingState.MANAGEMENT_RESPONSE)
    apex_action = services.add_corrective_action(
        finding_id=apex_finding.pk, actor=world.head, title="x", description="", owner=world.officer, due_date=DUE
    )

    as_of = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)
    overdue = set(overdue_corrective_actions(as_of=as_of).values_list("id", flat=True))  # one query, all tenants
    assert apex_action.pk in overdue
    assert beta_action.pk not in overdue


def test_completed_actions_are_never_overdue(world, make_finding, advance):
    finding = advance(make_finding(), FindingState.MANAGEMENT_RESPONSE)
    action = services.add_corrective_action(
        finding_id=finding.pk, actor=world.head, title="x", description="", owner=world.officer, due_date=DUE
    )
    go(finding, world.head, "start_actions")
    services.complete_corrective_action(action_id=action.pk, actor=world.officer, completion_note="done")
    assert action.pk not in _overdue_ids(world, datetime(2027, 1, 1, tzinfo=UTC))


def test_dashboard_reports_days_overdue_in_tenant_time(world, action_due_6_dec):
    as_of = datetime(2026, 12, 9, 23, 30, tzinfo=UTC)  # 10 Dec in Lagos
    data = dashboard(world.auditor, as_of=as_of)
    assert data["tenant"]["local_date"] == date(2026, 12, 10)
    assert data["corrective_actions"]["overdue"] == 1
    assert data["overdue_actions"][0].days_overdue == 4


def test_tenant_today_helper_matches_database(world):
    as_of = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)
    assert tenant_today(world.apex, as_of) == date(2026, 12, 7)
    assert tenant_today(world.beta, as_of) == date(2026, 12, 6)
    assert tenant_today(world.apex, as_of) - timedelta(days=1) == date(2026, 12, 6)
