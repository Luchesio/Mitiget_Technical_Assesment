"""Django admin is a *read-only* console for audit data.

All writes must go through ``apps.audit.services`` so that permissions, the state machine,
optimistic locking and history are always applied. Even if someone re-enabled editing
here, ``Finding.save()`` and the PostgreSQL triggers would still block illegal changes.
"""

from django.contrib import admin

from apps.audit.models import AIInteraction, CorrectiveAction, Finding, FindingHistory


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CorrectiveActionInline(admin.TabularInline):
    model = CorrectiveAction
    extra = 0
    can_delete = False
    fields = ("title", "owner", "due_date", "status", "completed_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Finding)
class FindingAdmin(ReadOnlyAdmin):
    list_display = ("title", "tenant", "department", "severity", "state", "version", "created_at")
    list_filter = ("tenant", "state", "severity")
    search_fields = ("title",)
    inlines = [CorrectiveActionInline]


@admin.register(CorrectiveAction)
class CorrectiveActionAdmin(ReadOnlyAdmin):
    list_display = ("title", "finding", "owner", "due_date", "status")
    list_filter = ("tenant", "status")


@admin.register(FindingHistory)
class FindingHistoryAdmin(ReadOnlyAdmin):
    list_display = ("finding", "sequence", "event_type", "from_state", "to_state", "actor", "created_at")
    list_filter = ("tenant", "event_type")


@admin.register(AIInteraction)
class AIInteractionAdmin(ReadOnlyAdmin):
    list_display = ("finding", "kind", "provider", "model_name", "used_fallback", "requested_by", "created_at")
    list_filter = ("kind", "provider", "used_fallback")
