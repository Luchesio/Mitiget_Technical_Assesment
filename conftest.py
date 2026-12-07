"""Shared pytest fixtures: two tenants, a hierarchy, users in each role, and helpers."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import Group
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.audit import services
from apps.audit.models import Finding, FindingState, Severity
from apps.audit.roles import AUDIT_ADMIN, AUDITOR, ensure_roles
from apps.audit.selectors import tenant_today
from apps.audit.tests.helpers import go
from apps.tenancy.models import OrgNode, Tenant

N = OrgNode.NodeType


def _user(tenant, username, role=None, **extra):
    user = User.objects.create_user(
        username=username, password="pw", tenant=tenant, first_name=username.title(), **extra
    )
    if role:
        user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)  # fresh instance: no stale permission cache


@pytest.fixture
def world(db):
    """Apex (Lagos) with a 5-level tree and every role; Beta (London) for isolation tests."""
    ensure_roles()
    apex = Tenant.objects.create(name="Apex Holdings", slug="apex", timezone="Africa/Lagos")
    beta = Tenant.objects.create(name="Beta Bank", slug="beta", timezone="Europe/London")

    w = SimpleNamespace(apex=apex, beta=beta)
    w.auditor = _user(apex, "auditor", AUDITOR)
    w.auditor2 = _user(apex, "auditor2", AUDITOR)
    w.admin = _user(apex, "auditadmin", AUDIT_ADMIN)
    w.head = _user(apex, "head")
    w.officer = _user(apex, "officer")
    w.superadmin = _user(apex, "superadmin")  # tenant super admin – no audit rights
    w.beta_auditor = _user(beta, "betaauditor", AUDITOR)
    w.beta_head = _user(beta, "betahead")

    sub = OrgNode.objects.create(tenant=apex, name="Apex Bank", node_type=N.SUBSIDIARY)
    branch = OrgNode.objects.create(tenant=apex, name="Lagos", node_type=N.BRANCH, parent=sub)
    division = OrgNode.objects.create(tenant=apex, name="Operations", node_type=N.DIVISION, parent=branch)
    w.subsidiary, w.division = sub, division
    w.dept = OrgNode.objects.create(tenant=apex, name="Payments", node_type=N.DEPARTMENT, parent=division, head=w.head)
    w.unit = OrgNode.objects.create(tenant=apex, name="Settlement", node_type=N.UNIT, parent=w.dept)
    other_sub = OrgNode.objects.create(tenant=apex, name="Apex Insurance", node_type=N.SUBSIDIARY)
    ob = OrgNode.objects.create(tenant=apex, name="Abuja", node_type=N.BRANCH, parent=other_sub)
    od = OrgNode.objects.create(tenant=apex, name="Claims Div", node_type=N.DIVISION, parent=ob)
    w.other_subsidiary = other_sub
    w.claims = OrgNode.objects.create(tenant=apex, name="Claims", node_type=N.DEPARTMENT, parent=od, head=w.head)

    bs = OrgNode.objects.create(tenant=beta, name="Beta Plc", node_type=N.SUBSIDIARY)
    bb = OrgNode.objects.create(tenant=beta, name="HQ", node_type=N.BRANCH, parent=bs)
    bd = OrgNode.objects.create(tenant=beta, name="Ops", node_type=N.DIVISION, parent=bb)
    w.beta_dept = OrgNode.objects.create(
        tenant=beta, name="Treasury", node_type=N.DEPARTMENT, parent=bd, head=w.beta_head
    )
    return w


@pytest.fixture
def make_finding(world):
    def _make(department=None, actor=None, severity=Severity.HIGH, title="Approvals bypassed"):
        return services.create_finding(
            actor=actor or world.auditor,
            department=department or world.dept,
            title=title,
            description="Payments released without second approval 14 times.",
            severity=severity,
        )

    return _make


@pytest.fixture
def advance(world):
    """Drive a finding to ``target`` state through the real service layer."""

    def _advance(finding: Finding, target: str, *, complete_actions: bool = True) -> Finding:
        path = [
            (FindingState.OPEN, world.auditor, "open"),
            (FindingState.MANAGEMENT_RESPONSE, world.admin, "request_response"),
            (FindingState.ACTION_IN_PROGRESS, world.head, "start_actions"),
            (FindingState.VERIFIED, world.auditor2, "verify"),
            (FindingState.CLOSED, world.admin, "close"),
        ]
        for _state, actor, action in path:
            finding.refresh_from_db()
            if finding.state == target:
                break
            if action == "start_actions":
                services.add_corrective_action(
                    finding_id=finding.pk,
                    actor=world.head,
                    title="Fix it",
                    description="",
                    owner=world.officer,
                    due_date=tenant_today(world.apex) + timedelta(days=10),
                )
            if action == "verify" and complete_actions:
                for a in finding.corrective_actions.filter(status="open"):
                    services.complete_corrective_action(action_id=a.pk, actor=world.officer, completion_note="done")
            finding = go(finding, actor, action)
        finding.refresh_from_db()
        assert finding.state == target, f"could not reach {target}, stuck at {finding.state}"
        return finding

    return _advance


@pytest.fixture
def api():
    def _client(user) -> APIClient:
        client = APIClient()
        client.force_authenticate(user)
        return client

    return _client
