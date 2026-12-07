"""Custom user model.

Always define a custom user model at the *start* of a Django project – swapping it
later is painful. Ours adds the tenant the user belongs to.
"""

import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # NULL tenant = platform staff (Django admin only, no access to tenant data APIs).
    tenant = models.ForeignKey("tenancy.Tenant", on_delete=models.PROTECT, null=True, blank=True, related_name="users")
    job_title = models.CharField(max_length=120, blank=True)

    class Meta:
        constraints = [
            # Target for composite FKs (tenant_id, user_id) – lets the database refuse to
            # assign a corrective action to a user from another tenant.
            models.UniqueConstraint(fields=["tenant", "id"], name="user_tenant_id_uniq"),
        ]

    @property
    def full_name(self) -> str:
        return self.get_full_name() or self.username

    def __str__(self) -> str:
        return self.full_name
