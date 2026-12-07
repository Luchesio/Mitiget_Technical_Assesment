"""Real concurrency: two threads, two database connections, released at the same instant."""

import threading

import pytest
from django.db import close_old_connections, connection

from apps.audit import services
from apps.audit.models import Finding, FindingHistory, FindingState
from apps.core.errors import DomainError

S = FindingState


def _race(finding_id, calls):
    """Run ``calls`` = [(actor, action, version, reason)] concurrently; return outcomes."""
    barrier = threading.Barrier(len(calls))
    outcomes = [None] * len(calls)

    def worker(i, actor, action, version, reason):
        try:
            barrier.wait()
            services.transition_finding(
                finding_id=finding_id, actor=actor, action=action, expected_version=version, reason=reason
            )
            outcomes[i] = "ok"
        except DomainError as exc:
            outcomes[i] = exc.code
        finally:
            connection.close()  # each thread has its own connection
            close_old_connections()

    threads = [threading.Thread(target=worker, args=(i, *call)) for i, call in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return outcomes


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("attempt", range(3))
def test_two_auditors_verify_at_the_same_moment(world, make_finding, advance, attempt):
    finding = advance(make_finding(), S.ACTION_IN_PROGRESS)
    for a in finding.corrective_actions.all():
        services.complete_corrective_action(action_id=a.pk, actor=world.officer, completion_note="done")
    finding.refresh_from_db()
    v = finding.version

    outcomes = _race(finding.pk, [(world.auditor, "verify", v, ""), (world.auditor2, "verify", v, "")])

    assert sorted(outcomes) == ["concurrent_modification", "ok"]
    finding.refresh_from_db()
    assert finding.state == S.VERIFIED and finding.version == v + 1
    assert FindingHistory.objects.filter(finding=finding, to_state=S.VERIFIED).count() == 1


@pytest.mark.django_db(transaction=True)
def test_verify_and_stale_reopen_only_one_wins(world, make_finding, advance):
    finding = advance(make_finding(), S.ACTION_IN_PROGRESS)
    for a in finding.corrective_actions.all():
        services.complete_corrective_action(action_id=a.pk, actor=world.officer, completion_note="done")
    finding.refresh_from_db()
    v = finding.version

    outcomes = _race(
        finding.pk, [(world.auditor, "verify", v, ""), (world.auditor2, "reopen", v, "evidence incomplete")]
    )

    assert outcomes.count("ok") == 1
    assert outcomes[1] in {"concurrent_modification", "invalid_transition"}
    assert Finding.objects.get(pk=finding.pk).state == S.VERIFIED


@pytest.mark.django_db(transaction=True)
def test_reopen_and_close_on_verified_finding(world, make_finding, advance):
    finding = advance(make_finding(), S.VERIFIED)
    v = finding.version

    outcomes = _race(finding.pk, [(world.auditor, "reopen", v, "re-test failed"), (world.admin, "close", v, "")])

    assert sorted(outcomes) == ["concurrent_modification", "ok"]
    final = Finding.objects.get(pk=finding.pk)
    assert final.state in {S.OPEN, S.CLOSED}
    # The ledger shows exactly one of the two outcomes, never both.
    assert FindingHistory.objects.filter(finding=finding, from_state=S.VERIFIED).count() == 1
