"""HTTP behaviour: tenant isolation, error envelope, versions/ETags, validation, AI."""

from datetime import timedelta
from json import dumps

import httpx
import pytest

from apps.audit.ai import providers
from apps.audit.models import AIInteraction, FindingState
from apps.audit.selectors import tenant_today

S = FindingState


def url(finding, suffix=""):
    return f"/api/v1/findings/{finding.pk}/{suffix}"


# --------------------------------------------------------------------------- tenancy
def test_other_tenant_gets_404_everywhere(world, make_finding, api):
    finding = make_finding()
    client = api(world.beta_auditor)
    for path in ["", "history/", "history/verify/", "actions/"]:
        r = client.get(url(finding, path))
        assert r.status_code == 404, path
        assert r.json()["error"]["code"] == "not_found"
    r = client.post(url(finding, "transition/"), {"action": "open", "version": 1}, format="json")
    assert r.status_code == 404
    assert client.get("/api/v1/findings/").json()["count"] == 0


def test_cannot_raise_finding_against_another_tenants_department(world, api):
    r = api(world.auditor).post(
        "/api/v1/findings/",
        {"department": str(world.beta_dept.pk), "title": "t", "description": "d", "severity": "low"},
        format="json",
    )
    assert r.status_code == 400
    assert "department" in r.json()["error"]["details"]


def test_findings_must_target_a_department_node(world, api):
    r = api(world.auditor).post(
        "/api/v1/findings/",
        {"department": str(world.unit.pk), "title": "t", "description": "d", "severity": "low"},
        format="json",
    )
    assert r.status_code == 400


def test_org_node_filter_includes_descendants(world, make_finding, api):
    make_finding(department=world.dept)
    make_finding(department=world.claims, title="Claims issue")
    client = api(world.auditor)
    assert client.get("/api/v1/findings/", {"org_node": world.subsidiary.pk}).json()["count"] == 1
    assert client.get("/api/v1/findings/", {"org_node": world.other_subsidiary.pk}).json()["count"] == 1
    assert client.get("/api/v1/findings/").json()["count"] == 2


# --------------------------------------------------------------------------- create & transition
def test_create_then_transition_with_if_match(world, api):
    client = api(world.auditor)
    r = client.post(
        "/api/v1/findings/",
        {"department": str(world.dept.pk), "title": "Bypass", "description": "14 times", "severity": "high"},
        format="json",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["state"] == S.DRAFT and r["ETag"] == '"1"'
    assert [a["action"] for a in body["allowed_actions"]] == ["open"]

    r = client.post(
        f"/api/v1/findings/{body['id']}/transition/", {"action": "open"}, format="json", HTTP_IF_MATCH='"1"'
    )
    assert r.status_code == 200
    assert r.json()["state"] == S.OPEN and r["ETag"] == '"2"'


def test_error_envelope_for_each_failure_mode(world, make_finding, advance, api):
    finding = make_finding()
    client = api(world.auditor)

    r = client.post(url(finding, "transition/"), {"action": "open"}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (428, "version_required")

    r = client.post(url(finding, "transition/"), {"action": "open", "version": 99}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "concurrent_modification")

    r = client.post(url(finding, "transition/"), {"action": "close", "version": 1}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (403, "transition_forbidden")

    r = client.post(url(finding, "transition/"), {"action": "verify", "version": 1}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "invalid_transition")

    r = client.post(url(finding, "transition/"), {"action": "fly"}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (400, "validation_error")

    advanced = advance(finding, S.ACTION_IN_PROGRESS)
    r = client.post(url(finding, "transition/"), {"action": "verify", "version": advanced.version}, format="json")
    assert (r.status_code, r.json()["error"]["code"]) == (422, "transition_precondition_failed")


def test_super_admin_without_module_rights_is_forbidden(world, make_finding, api):
    finding = make_finding()
    r = api(world.superadmin).post(url(finding, "transition/"), {"action": "open", "version": 1}, format="json")
    assert r.status_code == 403
    r = api(world.superadmin).post(
        "/api/v1/findings/",
        {"department": str(world.dept.pk), "title": "t", "description": "d", "severity": "low"},
        format="json",
    )
    assert r.status_code == 403


def test_patch_uses_optimistic_locking_and_logs_a_diff(world, make_finding, api):
    finding = make_finding()
    client = api(world.auditor)
    r = client.patch(url(finding), {"severity": "critical", "version": 1}, format="json")
    assert r.status_code == 200 and r.json()["version"] == 2
    entry = finding.history.order_by("-sequence").first()
    assert entry.changes == {"severity": {"from": "high", "to": "critical"}}

    r = client.patch(url(finding), {"title": "late edit", "version": 1}, format="json")
    assert r.status_code == 409


# --------------------------------------------------------------------------- corrective actions
def test_corrective_action_rules(world, make_finding, advance, api):
    finding = advance(make_finding(), S.MANAGEMENT_RESPONSE)
    head = api(world.head)
    today = tenant_today(world.apex)

    r = head.post(
        url(finding, "actions/"),
        {"title": "x", "owner": str(world.officer.pk), "due_date": str(today - timedelta(days=1))},
        format="json",
    )
    assert r.status_code == 400  # past due date (in Lagos)

    r = head.post(
        url(finding, "actions/"),
        {"title": "x", "owner": str(world.beta_head.pk), "due_date": str(today)},
        format="json",
    )
    assert r.status_code == 400  # owner from another tenant

    r = api(world.officer).post(
        url(finding, "actions/"), {"title": "x", "owner": str(world.officer.pk), "due_date": str(today)}, format="json"
    )
    assert r.status_code == 403  # only finding owner / audit admin

    r = head.post(
        url(finding, "actions/"),
        {"title": "Fix", "owner": str(world.officer.pk), "due_date": str(today)},
        format="json",
    )
    assert r.status_code == 201
    action_id = r.json()["id"]

    r = head.patch(
        f"/api/v1/corrective-actions/{action_id}/", {"due_date": str(today + timedelta(days=30))}, format="json"
    )
    assert r.status_code == 400  # moving a deadline needs a reason
    r = head.patch(
        f"/api/v1/corrective-actions/{action_id}/",
        {"due_date": str(today + timedelta(days=30)), "reason": "Vendor delay"},
        format="json",
    )
    assert r.status_code == 200

    r = api(world.officer).post(
        f"/api/v1/corrective-actions/{action_id}/complete/", {"completion_note": "done"}, format="json"
    )
    assert r.status_code == 409  # finding not yet in action_in_progress


# --------------------------------------------------------------------------- AI
def test_ai_suggestions_fall_back_without_a_key(world, make_finding, api, settings):
    settings.AI_API_KEY = ""
    finding = make_finding()
    r = api(world.auditor).post(url(finding, "ai/suggestions/"))
    assert r.status_code == 200
    body = r.json()
    assert body["meta"]["used_fallback"] is True
    assert body["corrective_actions"] and "suggested_due_date" in body["corrective_actions"][0]
    assert AIInteraction.objects.filter(finding=finding, used_fallback=True).count() == 1
    finding.refresh_from_db()
    assert finding.version == 1  # advisory only: nothing changed


def test_ai_uses_llm_output_when_valid(world, make_finding, api, settings, monkeypatch):
    settings.AI_API_KEY = "test-key"
    llm_json = {
        "suggested_severity": "critical",
        "severity_rationale": "Repeated override of a key payment control.",
        "root_cause_hypotheses": ["Override permission granted too widely"],
        "corrective_actions": [
            {
                "title": "Remove override",
                "description": "Disable it",
                "suggested_owner_role": "IT",
                "suggested_due_in_days": 14,
            }
        ],
        "regulatory_considerations": [],
    }

    def fake_post(url, headers, json, timeout):  # noqa: A002 - mirrors httpx.post's signature
        assert url.endswith("/chat/completions") and headers["Authorization"] == "Bearer test-key"
        content = "```json\n" + dumps(llm_json) + "\n```"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}]}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(providers.httpx, "post", fake_post)
    r = api(world.auditor).post(url(make_finding(), "ai/suggestions/"))
    body = r.json()
    assert body["meta"]["used_fallback"] is False
    assert body["suggested_severity"] == "critical" and body["severity_differs_from_recorded"] is True
    assert body["corrective_actions"][0]["suggested_due_date"] == str(tenant_today(world.apex) + timedelta(days=14))


def test_ai_invalid_output_falls_back(world, make_finding, api, settings, monkeypatch):
    settings.AI_API_KEY = "test-key"

    def fake_post(url, headers, json, timeout):  # noqa: A002
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"severity": "very bad"}'}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(providers.httpx, "post", fake_post)
    body = api(world.auditor).post(url(make_finding(), "ai/suggestions/")).json()
    assert body["meta"]["used_fallback"] is True
    assert "failed validation" in body["meta"]["fallback_reason"]


def test_ai_summary_is_grounded_in_history(world, make_finding, advance, api):
    finding = advance(make_finding(), S.OPEN)
    body = api(world.auditor).post(url(finding, "ai/summary/")).json()
    assert len(body["timeline"]) == 2
    assert "WAT" in body["timeline"][0]  # Lagos local time, not UTC


def test_ai_is_forbidden_for_unrelated_users(world, make_finding, api):
    assert api(world.officer).post(url(make_finding(), "ai/summary/")).status_code == 403


# --------------------------------------------------------------------------- misc
def test_health_and_schema_are_available(db, client):
    assert client.get("/api/health/").json()["database"] == "ok"
    assert client.get("/api/schema/").status_code == 200


@pytest.mark.parametrize("user_attr", ["auditor", "head"])
def test_me_endpoint(world, api, user_attr):
    body = api(getattr(world, user_attr)).get("/api/v1/auth/me/").json()
    assert body["tenant"]["timezone"] == "Africa/Lagos"
