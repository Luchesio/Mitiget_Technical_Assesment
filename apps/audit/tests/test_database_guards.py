"""Illegal changes are impossible 'regardless of which view or admin screen is used'.

These tests bypass the service layer on purpose: model.save(), QuerySet.update() and raw
SQL must all be stopped by the model guard or by PostgreSQL itself.
"""

import itertools

import pytest
from django.db import IntegrityError, connection, transaction

from apps.audit.history import verify_chain
from apps.audit.models import Finding, FindingHistory, FindingState, IllegalStateWrite
from apps.audit.state_machine import ALLOWED_EDGES

S = FindingState


def test_model_save_refuses_a_state_change(world, make_finding):
    finding = make_finding()
    finding.state = S.CLOSED
    with pytest.raises(IllegalStateWrite):
        finding.save()


def test_new_finding_must_start_as_draft(world):
    finding = Finding(
        tenant=world.apex,
        department=world.dept,
        title="t",
        description="d",
        severity="low",
        created_by=world.auditor,
        state=S.OPEN,
    )
    with pytest.raises(IllegalStateWrite):
        finding.save()


def test_queryset_update_cannot_skip_the_workflow(world, make_finding):
    finding = make_finding()
    with pytest.raises(IntegrityError, match="illegal state transition draft -> closed"), transaction.atomic():
        Finding.objects.filter(pk=finding.pk).update(state=S.CLOSED, version=finding.version + 1)


def test_state_change_without_version_bump_is_rejected(world, make_finding):
    finding = make_finding()
    with pytest.raises(IntegrityError, match="must increment version"), transaction.atomic():
        Finding.objects.filter(pk=finding.pk).update(state=S.OPEN)


def test_database_trigger_matches_transition_table(world, make_finding):
    """Try all 30 possible (from, to) pairs in raw SQL; exactly the six legal edges may pass."""
    finding = make_finding()
    allowed_by_db = set()
    for source, target in itertools.product(S.values, S.values):
        if source == target:
            continue
        with connection.cursor() as cur:
            # Force the starting state with the trigger disabled (test-only), then re-enable it.
            cur.execute("SET CONSTRAINTS ALL IMMEDIATE")  # flush Django's deferred FK checks first
            cur.execute("ALTER TABLE audit_finding DISABLE TRIGGER audit_finding_guard")
            cur.execute("UPDATE audit_finding SET state = %s WHERE id = %s", [source, finding.pk])
            cur.execute("ALTER TABLE audit_finding ENABLE TRIGGER audit_finding_guard")
        try:
            with transaction.atomic(), connection.cursor() as cur:
                cur.execute(
                    "UPDATE audit_finding SET state = %s, version = version + 1 WHERE id = %s", [target, finding.pk]
                )
            allowed_by_db.add((source, target))
        except IntegrityError:
            pass
    assert allowed_by_db == set(ALLOWED_EDGES)


def test_history_is_append_only_in_python(world, make_finding):
    entry = make_finding().history.first()
    entry.reason = "rewritten"
    with pytest.raises(PermissionError):
        entry.save()
    with pytest.raises(PermissionError):
        entry.delete()
    with pytest.raises(PermissionError):
        FindingHistory.objects.filter(pk=entry.pk).update(reason="x")
    with pytest.raises(PermissionError):
        FindingHistory.objects.filter(pk=entry.pk).delete()


@pytest.mark.parametrize("sql", ["UPDATE audit_findinghistory SET reason = 'x'", "DELETE FROM audit_findinghistory"])
def test_history_is_append_only_in_postgres(world, make_finding, sql):
    make_finding()
    with pytest.raises(IntegrityError, match="append-only"), transaction.atomic(), connection.cursor() as cur:
        cur.execute(sql)


def test_hash_chain_detects_tampering(world, make_finding, advance):
    finding = advance(make_finding(), S.ACTION_IN_PROGRESS)
    assert verify_chain(finding).valid

    # Simulate a DBA with full privileges silently editing the past.
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        cur.execute("ALTER TABLE audit_findinghistory DISABLE TRIGGER audit_history_append_only")
        cur.execute(
            "UPDATE audit_findinghistory SET reason = 'nothing to see' WHERE finding_id = %s AND sequence = 2",
            [finding.pk],
        )
        cur.execute("ALTER TABLE audit_findinghistory ENABLE TRIGGER audit_history_append_only")

    result = verify_chain(finding)
    assert not result.valid
    assert result.first_broken_sequence == 2
    assert result.problem == "content was modified"


def test_composite_fk_blocks_cross_tenant_department(world, make_finding):
    finding = make_finding()
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cur:
        cur.execute("UPDATE audit_finding SET department_id = %s WHERE id = %s", [world.beta_dept.pk, finding.pk])


def test_tenant_of_a_finding_is_immutable(world, make_finding):
    finding = make_finding()
    with pytest.raises(IntegrityError), transaction.atomic():
        Finding.objects.filter(pk=finding.pk).update(tenant=world.beta)
