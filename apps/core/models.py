"""Shared abstract base models."""

import uuid

from django.db import models


class BaseModel(models.Model):
    """UUID primary key + created/updated timestamps.

    UUIDs (instead of 1, 2, 3...) stop users from guessing other tenants' record
    ids and make records safe to create in distributed systems.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
