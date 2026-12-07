from rest_framework import serializers

from apps.tenancy.models import OrgNode, Tenant


class TenantSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tenant
        fields = ["id", "name", "slug", "timezone"]


class OrgNodeSerializer(serializers.ModelSerializer):
    head_name = serializers.SerializerMethodField()

    class Meta:
        model = OrgNode
        fields = ["id", "name", "node_type", "parent", "depth", "head", "head_name"]

    def get_head_name(self, obj) -> str | None:
        return obj.head.full_name if obj.head_id else None
