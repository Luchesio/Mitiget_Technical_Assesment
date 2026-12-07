"""Tenants and the organisation hierarchy (thin slice of Challenge 1).

Tree storage: **adjacency list + materialised path**.

* ``parent`` (adjacency list) keeps writes simple and is the source of truth.
* ``path`` (e.g. ``"<sub-id>/<branch-id>/<division-id>/"``) lets us fetch a node and
  all its descendants with one indexed ``LIKE 'prefix%'`` query – no recursion.

The tree is shallow (5 fixed levels) and read far more than it is re-shaped, which
is exactly where a materialised path shines. Moving a subtree would rewrite the
``path`` of its descendants in one UPDATE (out of scope for Challenge 4).
"""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.core.models import BaseModel
from apps.tenancy.managers import TenantScopedQuerySet


def validate_timezone(value: str) -> None:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationError(f"'{value}' is not a valid IANA time zone (e.g. Africa/Lagos).") from exc


class Tenant(BaseModel):
    """A customer organisation, e.g. Apex Holdings. All business data hangs off a tenant."""

    name = models.CharField(max_length=200)
    slug = models.SlugField(max_length=60, unique=True)
    # Business time zone: drives calendar logic such as "is this action overdue today?"
    timezone = models.CharField(max_length=64, default="Africa/Lagos", validators=[validate_timezone])
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class OrgNodeQuerySet(TenantScopedQuerySet):
    org_path_field = "path"

    def descendants_of(self, node: OrgNode, include_self: bool = True) -> OrgNodeQuerySet:
        qs = self.filter(tenant_id=node.tenant_id, path__startswith=node.path)
        return qs if include_self else qs.exclude(pk=node.pk)


class OrgNode(BaseModel):
    """One node of a tenant's hierarchy: subsidiary → branch → division → department → unit."""

    class NodeType(models.TextChoices):
        SUBSIDIARY = "subsidiary", "Subsidiary"
        BRANCH = "branch", "Branch"
        DIVISION = "division", "Division"
        DEPARTMENT = "department", "Department"
        UNIT = "unit", "Unit"

    #: Which node type may sit directly under which parent type.
    ALLOWED_PARENT = {
        NodeType.SUBSIDIARY: None,
        NodeType.BRANCH: NodeType.SUBSIDIARY,
        NodeType.DIVISION: NodeType.BRANCH,
        NodeType.DEPARTMENT: NodeType.DIVISION,
        NodeType.UNIT: NodeType.DEPARTMENT,
    }

    tenant = models.ForeignKey(Tenant, on_delete=models.PROTECT, related_name="org_nodes")
    parent = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="children")
    node_type = models.CharField(max_length=20, choices=NodeType.choices)
    name = models.CharField(max_length=200)
    # The accountable head – for a department this is the "finding owner" in the workflow.
    head = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="headed_nodes"
    )
    path = models.CharField(max_length=512, editable=False, db_index=False)
    depth = models.PositiveSmallIntegerField(editable=False, default=0)

    objects = OrgNodeQuerySet.as_manager()

    class Meta:
        ordering = ["path"]
        constraints = [
            # Target for composite foreign keys (tenant_id, id) from business tables, so the
            # *database* guarantees a record and its node belong to the same tenant.
            models.UniqueConstraint(fields=["tenant", "id"], name="orgnode_tenant_id_uniq"),
            models.UniqueConstraint(fields=["parent", "name"], name="orgnode_unique_name_per_parent"),
        ]
        indexes = [
            # varchar_pattern_ops makes `path LIKE 'abc/%'` use the index regardless of collation.
            models.Index(fields=["path"], name="orgnode_path_like_idx", opclasses=["varchar_pattern_ops"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_node_type_display()}: {self.name}"

    def clean(self) -> None:
        expected_parent_type = self.ALLOWED_PARENT[self.node_type]
        if expected_parent_type is None and self.parent_id:
            raise ValidationError({"parent": "A subsidiary is a top-level node and cannot have a parent."})
        if expected_parent_type is not None:
            if not self.parent_id:
                raise ValidationError({"parent": f"A {self.node_type} must sit under a {expected_parent_type}."})
            if self.parent.node_type != expected_parent_type:
                raise ValidationError({"parent": f"A {self.node_type} must sit under a {expected_parent_type}."})
            if self.parent.tenant_id != self.tenant_id:
                raise ValidationError({"parent": "Parent belongs to another tenant."})

    def save(self, *args, **kwargs) -> None:
        self.full_clean(exclude=["path", "depth"])
        if self.parent_id:
            self.path = f"{self.parent.path}{self.id}/"
            self.depth = self.parent.depth + 1
        else:
            self.path = f"{self.id}/"
            self.depth = 0
        super().save(*args, **kwargs)

    def ancestors(self) -> models.QuerySet[OrgNode]:
        ids = [part for part in self.path.split("/") if part]
        return OrgNode.objects.filter(pk__in=ids).order_by("depth")
