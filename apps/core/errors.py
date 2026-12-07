"""Domain errors.

These are plain Python exceptions, deliberately *not* tied to Django REST Framework,
so the service layer can be called from the API, the admin, management commands or a
background worker. ``apps.core.exceptions.api_exception_handler`` turns them into
HTTP responses with a consistent JSON envelope.
"""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """Base class for business-rule violations."""

    http_status: int = 400
    code: str = "domain_error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ValidationFailed(DomainError):
    http_status = 400
    code = "validation_error"


class NotFound(DomainError):
    """Also used for records that belong to another tenant – we never confirm they exist."""

    http_status = 404
    code = "not_found"


class Forbidden(DomainError):
    http_status = 403
    code = "forbidden"


class TransitionForbidden(Forbidden):
    code = "transition_forbidden"


class InvalidTransition(DomainError):
    """The requested transition is not allowed from the finding's current state."""

    http_status = 409
    code = "invalid_transition"


class ConcurrencyConflict(DomainError):
    """The client acted on a stale version – somebody else changed the record first."""

    http_status = 409
    code = "concurrent_modification"


class ResourceBusy(DomainError):
    """Another request held the row lock for longer than the configured lock timeout."""

    http_status = 409
    code = "resource_busy"


class GuardFailed(DomainError):
    """The transition is legal for the state, but a business precondition is not met."""

    http_status = 422
    code = "transition_precondition_failed"


class PreconditionRequired(DomainError):
    """RFC 6585 – the client must say which version it is changing."""

    http_status = 428
    code = "version_required"
