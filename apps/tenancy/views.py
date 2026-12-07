from django_filters import rest_framework as filters
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import viewsets

from apps.tenancy.models import OrgNode
from apps.tenancy.serializers import OrgNodeSerializer


class OrgNodeFilter(filters.FilterSet):
    descendants_of = filters.UUIDFilter(method="filter_descendants_of", label="Node id – returns it and its subtree")

    class Meta:
        model = OrgNode
        fields = ["node_type", "parent"]

    def filter_descendants_of(self, queryset, name, value):
        node = OrgNode.objects.for_user(self.request.user).filter(pk=value).first()
        return queryset.descendants_of(node) if node else queryset.none()


@extend_schema_view(
    list=extend_schema(tags=["organisation"], summary="List my organisation's hierarchy nodes"),
    retrieve=extend_schema(tags=["organisation"], summary="Get one hierarchy node"),
)
class OrgNodeViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only: lets API users pick a department when raising a finding."""

    serializer_class = OrgNodeSerializer
    filterset_class = OrgNodeFilter
    search_fields = ["name"]

    def get_queryset(self):
        return OrgNode.objects.for_user(self.request.user).select_related("head")
