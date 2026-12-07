"""Serializers = request validation + response shaping (FastAPI: Pydantic models).

Input serializers only validate and convert; the business rules live in ``services.py``.
Related-object fields are *tenant scoped*: a department or user id from another tenant
is reported as "does not exist", never as "forbidden" (no information leak).
"""

from __future__ import annotations

from zoneinfo import ZoneInfo

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.accounts.models import User
from apps.accounts.serializers import UserSummarySerializer
from apps.audit.models import CorrectiveAction, Finding, FindingHistory, Severity
from apps.audit.selectors import tenant_today
from apps.audit.state_machine import ACTION_NAMES, available_actions
from apps.tenancy.models import OrgNode


# --------------------------------------------------------------------------- #
# Tenant-scoped relation fields
# --------------------------------------------------------------------------- #
class TenantDepartmentField(serializers.PrimaryKeyRelatedField):
    def __init__(self, **kwargs):
        super().__init__(queryset=OrgNode.objects.all(), **kwargs)

    def get_queryset(self):
        user = self.context["request"].user
        return OrgNode.objects.for_user(user).filter(node_type=OrgNode.NodeType.DEPARTMENT)


class TenantUserField(serializers.PrimaryKeyRelatedField):
    def __init__(self, **kwargs):
        super().__init__(queryset=User.objects.all(), **kwargs)

    def get_queryset(self):
        user = self.context["request"].user
        return User.objects.filter(tenant_id=user.tenant_id, is_active=True)


class OrgNodeSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = OrgNode
        fields = ["id", "name", "node_type"]


# --------------------------------------------------------------------------- #
# Corrective actions
# --------------------------------------------------------------------------- #
class CorrectiveActionSerializer(serializers.ModelSerializer):
    owner = UserSummarySerializer(read_only=True)
    completed_by = UserSummarySerializer(read_only=True)
    is_overdue = serializers.BooleanField(read_only=True, default=False)
    days_overdue = serializers.SerializerMethodField()
    finding_title = serializers.CharField(source="finding.title", read_only=True)

    class Meta:
        model = CorrectiveAction
        fields = [
            "id",
            "finding",
            "finding_title",
            "title",
            "description",
            "owner",
            "due_date",
            "status",
            "is_overdue",
            "days_overdue",
            "completed_at",
            "completed_by",
            "completion_note",
            "created_at",
        ]
        read_only_fields = fields

    def get_days_overdue(self, obj) -> int:
        return max(getattr(obj, "days_overdue", 0) or 0, 0) if getattr(obj, "is_overdue", False) else 0


class CorrectiveActionCreateSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=255)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    owner = TenantUserField()
    due_date = serializers.DateField(help_text="Calendar date in your organisation's time zone.")

    def validate_due_date(self, value):
        today = tenant_today(self.context["request"].user.tenant)
        if value < today:
            raise serializers.ValidationError(f"Due date cannot be in the past (today is {today} in your time zone).")
        return value


class CorrectiveActionUpdateSerializer(CorrectiveActionCreateSerializer):
    reason = serializers.CharField(
        required=False, allow_blank=True, default="", help_text="Required when changing due_date."
    )

    def __init__(self, *args, **kwargs):
        kwargs["partial"] = True
        super().__init__(*args, **kwargs)


class CompleteActionSerializer(serializers.Serializer):
    completion_note = serializers.CharField(
        help_text="Evidence that the action is done (e.g. ticket, report reference)."
    )


# --------------------------------------------------------------------------- #
# Findings
# --------------------------------------------------------------------------- #
class FindingListSerializer(serializers.ModelSerializer):
    department = OrgNodeSummarySerializer(read_only=True)
    owner = serializers.SerializerMethodField(help_text="Head of the audited department")
    created_by = UserSummarySerializer(read_only=True)
    actions_total = serializers.IntegerField(read_only=True)
    actions_open = serializers.IntegerField(read_only=True)
    actions_overdue = serializers.IntegerField(read_only=True)

    class Meta:
        model = Finding
        fields = [
            "id",
            "title",
            "severity",
            "state",
            "version",
            "department",
            "owner",
            "created_by",
            "actions_total",
            "actions_open",
            "actions_overdue",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @extend_schema_field(UserSummarySerializer(allow_null=True))
    def get_owner(self, obj):
        head = obj.department.head
        return UserSummarySerializer(head).data if head else None


class AllowedActionSerializer(serializers.Serializer):
    action = serializers.CharField()
    target_state = serializers.CharField()
    reason_required = serializers.BooleanField()
    enabled = serializers.BooleanField()
    blocked_by = serializers.ListField(child=serializers.CharField())


class FindingDetailSerializer(FindingListSerializer):
    corrective_actions = CorrectiveActionSerializer(many=True, read_only=True)
    allowed_actions = serializers.SerializerMethodField(
        help_text="Transitions the *current user* may perform now; disabled ones list what blocks them."
    )

    class Meta(FindingListSerializer.Meta):
        fields = FindingListSerializer.Meta.fields + [
            "description",
            "state_changed_at",
            "corrective_actions",
            "allowed_actions",
        ]
        read_only_fields = fields

    @extend_schema_field(AllowedActionSerializer(many=True))
    def get_allowed_actions(self, obj):
        return available_actions(self.context["request"].user, obj)


class FindingCreateSerializer(serializers.Serializer):
    department = TenantDepartmentField(
        help_text="Id of the audited department (see GET /org-nodes/?node_type=department)"
    )
    title = serializers.CharField(max_length=255)
    description = serializers.CharField()
    severity = serializers.ChoiceField(choices=Severity.choices)


class FindingUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(
        required=False, min_value=1, help_text="Version you are editing (or send an If-Match header)."
    )
    department = TenantDepartmentField(required=False)
    title = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(required=False)
    severity = serializers.ChoiceField(choices=Severity.choices, required=False)


class TransitionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=[(a, a) for a in ACTION_NAMES])
    version = serializers.IntegerField(
        required=False, min_value=1, help_text="The version you saw (or send an If-Match header). Mandatory."
    )
    reason = serializers.CharField(required=False, allow_blank=True, default="", help_text="Mandatory for 'reopen'.")


# --------------------------------------------------------------------------- #
# History
# --------------------------------------------------------------------------- #
class FindingHistorySerializer(serializers.ModelSerializer):
    actor = UserSummarySerializer(read_only=True)
    created_at_local = serializers.SerializerMethodField(help_text="Timestamp in the tenant's time zone")

    class Meta:
        model = FindingHistory
        fields = [
            "sequence",
            "event_type",
            "from_state",
            "to_state",
            "actor",
            "reason",
            "changes",
            "created_at",
            "created_at_local",
            "prev_hash",
            "hash",
        ]
        read_only_fields = fields

    def get_created_at_local(self, obj) -> str:
        tz = ZoneInfo(self.context["tenant_timezone"])
        return obj.created_at.astimezone(tz).isoformat()


class ChainVerificationSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    entries_checked = serializers.IntegerField()
    head_hash = serializers.CharField()
    first_broken_sequence = serializers.IntegerField(allow_null=True)
    problem = serializers.CharField(allow_blank=True)


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
class DashboardTenantSerializer(serializers.Serializer):
    name = serializers.CharField()
    timezone = serializers.CharField()
    local_date = serializers.DateField()
    as_of_utc = serializers.DateTimeField()


class DashboardActionStatsSerializer(serializers.Serializer):
    open = serializers.IntegerField()
    completed = serializers.IntegerField()
    overdue = serializers.IntegerField()


class DashboardSerializer(serializers.Serializer):
    tenant = DashboardTenantSerializer()
    findings_by_state = serializers.DictField(child=serializers.IntegerField())
    open_findings_by_severity = serializers.DictField(child=serializers.IntegerField())
    corrective_actions = DashboardActionStatsSerializer()
    overdue_actions = CorrectiveActionSerializer(many=True)


# --------------------------------------------------------------------------- #
# Error envelope (documentation only)
# --------------------------------------------------------------------------- #
class _ErrorBody(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    details = serializers.DictField()


class ErrorSerializer(serializers.Serializer):
    error = _ErrorBody()
