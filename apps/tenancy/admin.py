from django.contrib import admin

from apps.tenancy.models import OrgNode, Tenant


@admin.register(Tenant)
class TenantAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "timezone", "is_active")
    search_fields = ("name", "slug")


@admin.register(OrgNode)
class OrgNodeAdmin(admin.ModelAdmin):
    list_display = ("name", "node_type", "tenant", "parent", "head", "depth")
    list_filter = ("tenant", "node_type")
    search_fields = ("name",)
    readonly_fields = ("path", "depth")
    raw_id_fields = ("parent", "head")
