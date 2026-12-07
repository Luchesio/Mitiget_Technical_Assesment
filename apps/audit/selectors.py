"""Read-side queries (the "Q" in a light CQRS split: services write, selectors read).

Two themes here:

* **Time zones.** Corrective action due dates are tenant-local calendar dates. "Overdue"
  means ``due_date < today *in the tenant's time zone*``. The server and database run in
  UTC, so between 23:00 and 24:00 UTC it is already *tomorrow* in Lagos (UTC+1). We let
  PostgreSQL compute the tenant-local date per row with ``timezone(tenant.tz, instant)``,
  which is correct for every tenant at once, including ones with daylight saving time.

* **No N+1 queries.** List endpoints use ``select_related`` for to-one relations and
  aggregate annotations for counts, so the number of queries is constant no matter how
  many rows are returned (proven in ``tests/test_query_counts.py``).
"""

from __future__ import annotations

from datetime import date, datetime

from django.db.models import (
    BooleanField,
    Count,
    DateField,
    DateTimeField,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    Q,
    QuerySet,
    Value,
)
from django.utils import timezone

from apps.audit.models import CorrectiveAction, Finding, FindingState


class TenantLocalDate(Func):
    """SQL: ``(timezone(<tz_name>, <instant>))::date`` – the calendar date in ``tz`` at ``instant``."""

    function = "timezone"
    template = "(%(function)s(%(expressions)s))::date"
    output_field = DateField()

    def __init__(self, tz_name_expression, instant: datetime):
        super().__init__(tz_name_expression, Value(instant, output_field=DateTimeField()))


class DateDiffDays(Func):
    """SQL: ``(<a> - <b>)`` on two dates – PostgreSQL returns whole days as an integer."""

    template = "(%(expressions)s)"
    arg_joiner = " - "
    output_field = IntegerField()


def _now(as_of: datetime | None) -> datetime:
    return as_of or timezone.now()


def tenant_today(tenant, as_of: datetime | None = None) -> date:
    """Python twin of :class:`TenantLocalDate` – used for validation and display."""
    from zoneinfo import ZoneInfo

    return _now(as_of).astimezone(ZoneInfo(tenant.timezone)).date()


# --------------------------------------------------------------------------- #
# Corrective actions
# --------------------------------------------------------------------------- #
def annotate_overdue(qs: QuerySet[CorrectiveAction], as_of: datetime | None = None) -> QuerySet[CorrectiveAction]:
    """Adds ``tenant_today``, ``is_overdue`` and ``days_overdue`` to every action row."""
    local_today = TenantLocalDate(F("tenant__timezone"), _now(as_of))
    return qs.annotate(tenant_today=local_today).annotate(
        is_overdue=ExpressionWrapper(
            Q(status=CorrectiveAction.Status.OPEN) & Q(due_date__lt=F("tenant_today")),
            output_field=BooleanField(),
        ),
        days_overdue=DateDiffDays(F("tenant_today"), F("due_date")),
    )


def overdue_corrective_actions(*, user=None, tenant=None, as_of: datetime | None = None) -> QuerySet[CorrectiveAction]:
    """Open actions whose due date has passed in their tenant's local calendar.

    Generated SQL (simplified)::

        SELECT ... FROM audit_correctiveaction a
        JOIN tenancy_tenant t ON t.id = a.tenant_id
        WHERE a.status = 'open'
          AND a.due_date < (timezone(t.timezone, %(as_of)s::timestamptz))::date
    """
    qs = CorrectiveAction.objects.all()
    if user is not None:
        qs = qs.for_user(user)
    if tenant is not None:
        qs = qs.for_tenant(tenant)
    return (
        annotate_overdue(qs, as_of)
        .filter(status=CorrectiveAction.Status.OPEN, is_overdue=True)
        .select_related("owner", "finding", "finding__department")
        .order_by("due_date", "created_at")
    )


def corrective_actions_for_list(user, as_of: datetime | None = None) -> QuerySet[CorrectiveAction]:
    return annotate_overdue(
        CorrectiveAction.objects.for_user(user).select_related(
            "owner", "completed_by", "finding", "finding__department"
        ),
        as_of,
    )


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #
def findings_with_counts(user, as_of: datetime | None = None) -> QuerySet[Finding]:
    """Findings for the user's tenant with owner/department/creator and action counts.

    One SQL query regardless of page size: to-one relations are JOINed and the three
    counts are ``COUNT(...) FILTER (WHERE ...)`` aggregates over a single join.
    """
    local_today = TenantLocalDate(F("tenant__timezone"), _now(as_of))
    return (
        Finding.objects.for_user(user)
        .select_related("department", "department__head", "created_by")
        .annotate(
            actions_total=Count("corrective_actions", distinct=True),
            actions_open=Count(
                "corrective_actions",
                filter=Q(corrective_actions__status=CorrectiveAction.Status.OPEN),
                distinct=True,
            ),
            actions_overdue=Count(
                "corrective_actions",
                filter=Q(
                    corrective_actions__status=CorrectiveAction.Status.OPEN,
                    corrective_actions__due_date__lt=local_today,
                ),
                distinct=True,
            ),
        )
    )


def dashboard(user, *, node=None, as_of: datetime | None = None) -> dict:
    """Aggregates for the audit dashboard, optionally limited to an org subtree."""
    findings = Finding.objects.for_user(user).within(node)
    actions = CorrectiveAction.objects.for_user(user).within(node)

    by_state = dict(findings.values_list("state").annotate(n=Count("id")).order_by())
    open_by_severity = dict(
        findings.exclude(state=FindingState.CLOSED).values_list("severity").annotate(n=Count("id")).order_by()
    )
    action_stats = annotate_overdue(actions, as_of).aggregate(
        open=Count("id", filter=Q(status=CorrectiveAction.Status.OPEN)),
        completed=Count("id", filter=Q(status=CorrectiveAction.Status.COMPLETED)),
        overdue=Count("id", filter=Q(is_overdue=True)),
    )
    overdue = overdue_corrective_actions(user=user, as_of=as_of)
    if node is not None:
        overdue = overdue.within(node)

    tenant = user.tenant
    return {
        "tenant": {
            "name": tenant.name,
            "timezone": tenant.timezone,
            "local_date": tenant_today(tenant, as_of),
            "as_of_utc": _now(as_of),
        },
        "findings_by_state": {state: by_state.get(state, 0) for state in FindingState.values},
        "open_findings_by_severity": open_by_severity,
        "corrective_actions": action_stats,
        "overdue_actions": list(overdue.order_by("-days_overdue", "due_date")[:20]),
    }
