from rest_framework import serializers

from apps.accounts.models import User
from apps.tenancy.serializers import TenantSerializer


class UserSummarySerializer(serializers.ModelSerializer):
    """Small, reusable representation of a user inside other payloads."""

    full_name = serializers.CharField(read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "full_name"]


class TenantUserSerializer(serializers.ModelSerializer):
    full_name = serializers.CharField(read_only=True)
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "full_name", "email", "job_title", "roles"]

    def get_roles(self, obj) -> list[str]:
        return sorted(group.name for group in obj.groups.all())


class MeSerializer(TenantUserSerializer):
    tenant = TenantSerializer(read_only=True)
    permissions = serializers.SerializerMethodField()
    heads_departments = serializers.SerializerMethodField()

    class Meta(TenantUserSerializer.Meta):
        fields = TenantUserSerializer.Meta.fields + ["tenant", "permissions", "heads_departments"]

    def get_permissions(self, obj) -> list[str]:
        return sorted(p for p in obj.get_all_permissions() if p.startswith("audit."))

    def get_heads_departments(self, obj) -> list[dict]:
        return [{"id": str(n.id), "name": n.name} for n in obj.headed_nodes.filter(node_type="department")]
