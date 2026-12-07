"""Reusable tenant scoping for any model.

Every business model gets a QuerySet subclass of :class:`TenantScopedQuerySet` so that
views can never "forget" to filter by tenant::

    Finding.objects.for_user(request.user)               # only my tenant
    Finding.objects.for_user(request.user).within(node)  # ...and only this subtree

FastAPI comparison: this replaces the ``Depends(get_current_tenant)`` + manual
``.where(Model.tenant_id == tenant.id)`` you would write on every query.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import models

if TYPE_CHECKING:  # pragma: no cover
    from apps.tenancy.models import OrgNode


class TenantScopedQuerySet(models.QuerySet):
    #: Name of the FK to Tenant on the model.
    tenant_field: str = "tenant"
    #: Lookup path to the materialised ``OrgNode.path`` of the record's node, e.g.
    #: ``"department__path"``. ``None`` means the model is not attached to the tree.
    org_path_field: str | None = None

    def for_tenant(self, tenant_or_id) -> TenantScopedQuerySet:
        tenant_id = getattr(tenant_or_id, "pk", tenant_or_id)
        return self.filter(**{f"{self.tenant_field}_id": tenant_id})

    def for_user(self, user) -> TenantScopedQuerySet:
        """Restrict to the user's tenant. Users without a tenant see nothing."""
        tenant_id = getattr(user, "tenant_id", None)
        if not tenant_id:
            return self.none()
        return self.for_tenant(tenant_id)

    def within(self, node: OrgNode | None) -> TenantScopedQuerySet:
        """Restrict to records attached to ``node`` or any of its descendants."""
        if node is None:
            return self
        if self.org_path_field is None:
            raise TypeError(f"{self.model.__name__} is not attached to the org hierarchy")
        return self.filter(
            **{f"{self.tenant_field}_id": node.tenant_id, f"{self.org_path_field}__startswith": node.path}
        )
