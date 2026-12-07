"""Global DRF permission classes."""

from rest_framework.permissions import BasePermission


class IsTenantMember(BasePermission):
    """Only users that belong to a tenant may call business endpoints.

    Platform staff (tenant = NULL) use the Django admin, never tenant data APIs.
    """

    message = "Your account is not attached to an organisation."

    def has_permission(self, request, view) -> bool:
        user = request.user
        return bool(user and user.is_authenticated and getattr(user, "tenant_id", None))
