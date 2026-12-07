"""Proof there are no N+1 queries: the query count does not grow with the number of rows."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.audit import services
from apps.audit.models import FindingState
from apps.audit.selectors import tenant_today


def _seed(world, make_finding, advance, n):
    for i in range(n):
        f = advance(make_finding(title=f"Finding {i}"), FindingState.MANAGEMENT_RESPONSE)
        for j in range(2):
            services.add_corrective_action(
                finding_id=f.pk,
                actor=world.head,
                title=f"a{j}",
                description="",
                owner=world.officer,
                due_date=tenant_today(world.apex) + timedelta(days=j),
            )


def _count(client, path):
    client.get(path)  # warm-up: per-user caches (tenant, permissions) are loaded once
    with CaptureQueriesContext(connection) as ctx:
        response = client.get(path)
    assert response.status_code == 200
    return len(ctx.captured_queries)


def test_findings_list_query_count_is_constant(world, make_finding, advance, api):
    client = api(world.auditor)
    _seed(world, make_finding, advance, 2)
    small = _count(client, "/api/v1/findings/?page_size=50")
    _seed(world, make_finding, advance, 12)
    large = _count(client, "/api/v1/findings/?page_size=50")
    assert small == large, f"{small} queries for 2 findings vs {large} for 14"
    assert large <= 4  # count + page (+ session/permission lookups)


def test_corrective_action_list_query_count_is_constant(world, make_finding, advance, api):
    client = api(world.auditor)
    _seed(world, make_finding, advance, 2)
    small = _count(client, "/api/v1/corrective-actions/?page_size=50")
    _seed(world, make_finding, advance, 10)
    large = _count(client, "/api/v1/corrective-actions/?page_size=50")
    assert small == large


def test_dashboard_query_count_is_constant(world, make_finding, advance, api):
    client = api(world.auditor)
    _seed(world, make_finding, advance, 2)
    small = _count(client, "/api/v1/dashboard/")
    _seed(world, make_finding, advance, 8)
    large = _count(client, "/api/v1/dashboard/")
    assert small == large
