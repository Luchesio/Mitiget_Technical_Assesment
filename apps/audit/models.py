"""Audit domain models.

Aggregate design (DDD): a **Finding** is the aggregate root. Its corrective actions and
history entries are only ever changed *through* the finding (row-locked, version
bumped, history appended) – see ``apps.audit.services``.

Defence in depth for the workflow rules:

1. **Service layer** (``services.py``) – the only code path that changes state; checks the
   transition table, the user's permission, guards and the expected version.
2. **Model layer** (this file) – ``Finding.save()`` refuses to persist a state change, and
   ``FindingHistory`` refuses updates/deletes, so the admin or a stray script can't bypass (1).
3. **Database layer** (migration ``0002_database_guards``) – PostgreSQL triggers reject
   illegal state pairs and any UPDATE/DELETE on history, even from raw SQL or
   ``QuerySet.update()``; composite foreign keys keep every row inside one tenant.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models

from apps.core.models import BaseModel
from apps.tenancy.managers import TenantScopedQuerySet


class FindingState(models.TextChoices):
    DRAFT = "draft", "Draft"
    OPEN = "open", "Open"
    MANAGEMENT_RESPONSE = "management_response", "Management response"
    ACTION_IN_PROGRESS = "action_in_progress", "Action in progress"
    VERIFIED = "verified", "Verified"
    CLOSED = "closed", "Closed"


class Severity(models.TextChoices):
    LOW = "low", "Low"
    MODERATE = "moderate", "Moderate"
    HIGH = "high", "High"
    CRITICAL = "critical", "Critical"


class IllegalStateWrite(Exception):
    """Raised when code tries to change ``Finding.state`` without the workflow service."""


# --------------------------------------------------------------------------- #
# Finding
# --------------------------------------------------------------------------- #
class FindingQuerySet(TenantScopedQuerySet):
    org_path_field = "department__path"


class Finding(BaseModel):
    """A control weakness raised during an internal audit."""

    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.PROTECT, related_name="findings")
    # The audited department. Its head is the "finding owner" in the workflow.
    department = models.ForeignKey("tenancy.OrgNode", on_delete=models.PROTECT, related_name="findings")
    title = models.CharField(max_length=255)
    description = models.TextField()
    severity = models.CharField(max_length=10, choices=Severity.choices)
    # editable=False: hidden from ModelForms/admin forms and read-only in DRF serializers.
    state = models.CharField(max_length=30, choices=FindingState.choices, default=FindingState.DRAFT, editable=False)
    # Optimistic-locking counter. Every change to the aggregate increments it.
    version = models.PositiveIntegerField(default=1, editable=False)
    state_changed_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="findings_raised")

    objects = FindingQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at"]
        permissions = [
            ("create_finding", "Auditor: raise findings and open drafts"),
            ("verify_finding", "Auditor: verify findings once all actions are complete"),
            ("reopen_finding", "Auditor: reopen a verified finding (reason required)"),
            ("administer_findings", "Audit admin: send findings for management response and close them"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(state__in=FindingState.values), name="finding_state_valid"),
            models.CheckConstraint(condition=models.Q(severity__in=Severity.values), name="finding_severity_valid"),
            models.CheckConstraint(condition=models.Q(version__gte=1), name="finding_version_positive"),
            # Target for composite FKs from corrective actions / history.
            models.UniqueConstraint(fields=["tenant", "id"], name="finding_tenant_id_uniq"),
        ]
        indexes = [
            models.Index(fields=["tenant", "state"], name="finding_tenant_state_idx"),
            models.Index(fields=["tenant", "severity"], name="finding_tenant_severity_idx"),
        ]

    def __str__(self) -> str:
        return self.title

    # -- guard against bypassing the workflow --------------------------------
    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._persisted_state = instance.__dict__.get("state")
        return instance

    def refresh_from_db(self, *args, **kwargs) -> None:
        super().refresh_from_db(*args, **kwargs)
        self._persisted_state = self.__dict__.get("state")

    def save(self, *args, **kwargs) -> None:
        if self._state.adding:
            if self.state != FindingState.DRAFT:
                raise IllegalStateWrite("New findings must start in the 'draft' state.")
        else:
            persisted = getattr(self, "_persisted_state", None)
            if persisted is None:  # instance built by hand rather than loaded – ask the DB
                persisted = type(self).objects.filter(pk=self.pk).values_list("state", flat=True).first()
            if self.__dict__.get("state") != persisted:
                raise IllegalStateWrite(
                    "Finding.state can only change through apps.audit.services.transition_finding()."
                )
        super().save(*args, **kwargs)
        self._persisted_state = self.__dict__.get("state")


# --------------------------------------------------------------------------- #
# Corrective action
# --------------------------------------------------------------------------- #
class CorrectiveActionQuerySet(TenantScopedQuerySet):
    org_path_field = "finding__department__path"


class CorrectiveAction(BaseModel):
    """A remediation task that fixes (part of) a finding."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        COMPLETED = "completed", "Completed"

    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.PROTECT, related_name="corrective_actions")
    finding = models.ForeignKey(Finding, on_delete=models.PROTECT, related_name="corrective_actions")
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="corrective_actions_owned"
    )
    # A *calendar date in the tenant's time zone* ("due 30 June" in Lagos), not an instant.
    # Overdue-ness is computed against "today in the tenant's time zone" – see selectors.py.
    due_date = models.DateField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    completion_note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")

    objects = CorrectiveActionQuerySet.as_manager()

    class Meta:
        ordering = ["due_date", "created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(status="open", completed_at__isnull=True)
                    | models.Q(status="completed", completed_at__isnull=False, completed_by__isnull=False)
                ),
                name="action_completion_consistent",
            ),
        ]
        indexes = [
            # Serves the overdue query: open actions ordered/filtered by due date.
            models.Index(fields=["tenant", "due_date"], name="action_open_due_idx", condition=models.Q(status="open")),
            models.Index(fields=["owner", "status"], name="action_owner_status_idx"),
        ]

    def __str__(self) -> str:
        return self.title


# --------------------------------------------------------------------------- #
# Finding history – append-only, hash-chained ledger
# --------------------------------------------------------------------------- #
class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):  # noqa: D401
        raise PermissionError("Finding history is append-only; updates are not allowed.")

    def delete(self):
        raise PermissionError("Finding history is append-only; deletes are not allowed.")

    def for_user(self, user):
        tenant_id = getattr(user, "tenant_id", None)
        return self.filter(tenant_id=tenant_id) if tenant_id else self.none()


class FindingHistory(models.Model):
    """Who changed what, when, from which state to which, and why.

    Each entry stores ``hash = sha256(prev_hash + canonical_json(entry))``. Changing or
    removing any past entry breaks every hash after it, so tampering is *detectable*
    (``GET /findings/{id}/history/verify/``) even by someone with direct DB access.
    """

    class EventType(models.TextChoices):
        CREATED = "created", "Finding created"
        UPDATED = "updated", "Finding details updated"
        TRANSITION = "transition", "State transition"
        ACTION_ADDED = "action_added", "Corrective action added"
        ACTION_UPDATED = "action_updated", "Corrective action updated"
        ACTION_COMPLETED = "action_completed", "Corrective action completed"

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.PROTECT, related_name="+")
    finding = models.ForeignKey(Finding, on_delete=models.PROTECT, related_name="history")
    sequence = models.PositiveIntegerField()
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    from_state = models.CharField(max_length=30, blank=True)
    to_state = models.CharField(max_length=30, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reason = models.TextField(blank=True)
    # Field-level diff, e.g. {"severity": {"from": "moderate", "to": "high"}}
    changes = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField()
    prev_hash = models.CharField(max_length=64)
    hash = models.CharField(max_length=64, unique=True)

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ["finding", "sequence"]
        verbose_name_plural = "finding history"
        constraints = [
            # Also prevents two writers from forking the chain.
            models.UniqueConstraint(fields=["finding", "sequence"], name="history_finding_sequence_uniq"),
        ]

    def __str__(self) -> str:
        return f"#{self.sequence} {self.event_type} {self.from_state}->{self.to_state}"

    def save(self, *args, **kwargs) -> None:
        if not self._state.adding:
            raise PermissionError("Finding history is append-only; updates are not allowed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Finding history is append-only; deletes are not allowed.")


# --------------------------------------------------------------------------- #
# AI interaction log – AI use must be as traceable as human decisions
# --------------------------------------------------------------------------- #
class AIInteraction(models.Model):
    class Kind(models.TextChoices):
        SUGGESTION = "suggestion", "Corrective action suggestion"
        SUMMARY = "summary", "Regulator summary"

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.PROTECT, related_name="+")
    finding = models.ForeignKey(Finding, on_delete=models.PROTECT, related_name="ai_interactions")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    provider = models.CharField(max_length=60)
    model_name = models.CharField(max_length=120, blank=True)
    prompt_version = models.CharField(max_length=20)
    input_digest = models.CharField(max_length=64, help_text="sha256 of the prompt sent to the model")
    output = models.JSONField()
    used_fallback = models.BooleanField(default=False)
    fallback_reason = models.CharField(max_length=255, blank=True)
    latency_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.kind} by {self.provider} for finding {self.finding_id}"
