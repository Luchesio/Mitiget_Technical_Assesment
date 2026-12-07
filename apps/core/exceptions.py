"""One error format for the whole API.

Every error response looks like::

    {
      "error": {
        "code": "concurrent_modification",
        "message": "Finding was changed by someone else ...",
        "details": {...}
      }
    }

so a frontend (or an auditor reading logs) can branch on ``code`` instead of parsing text.
"""

from __future__ import annotations

import logging

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, OperationalError
from django.http import Http404
from rest_framework import exceptions as drf_exceptions
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from apps.core.errors import DomainError

logger = logging.getLogger(__name__)

# PostgreSQL SQLSTATE codes we translate into friendly API errors.
SQLSTATE_CHECK_VIOLATION = "23514"  # raised by our triggers and CHECK constraints
SQLSTATE_FOREIGN_KEY_VIOLATION = "23503"  # e.g. composite tenant FKs
SQLSTATE_LOCK_NOT_AVAILABLE = "55P03"  # lock_timeout expired


def _envelope(code: str, message: str, details=None, http_status: int = 400) -> Response:
    return Response(
        {"error": {"code": code, "message": message, "details": details or {}}},
        status=http_status,
    )


def _sqlstate(exc: Exception) -> str | None:
    cause = exc.__cause__
    return getattr(cause, "sqlstate", None)


def api_exception_handler(exc, context):
    # 1. Our own business errors
    if isinstance(exc, DomainError):
        return _envelope(exc.code, exc.message, exc.details, exc.http_status)

    # 2. Database guards (triggers / constraints) – last line of defence
    if isinstance(exc, IntegrityError):
        state = _sqlstate(exc)
        if state == SQLSTATE_CHECK_VIOLATION:
            return _envelope(
                "database_guard_violation",
                "The database rejected this change because it breaks a workflow rule.",
                {"reason": str(exc.__cause__ or exc).splitlines()[0]},
                status.HTTP_409_CONFLICT,
            )
        if state == SQLSTATE_FOREIGN_KEY_VIOLATION:
            return _envelope(
                "cross_tenant_reference",
                "A referenced record does not exist in your organisation.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )
        logger.exception("Unhandled integrity error")
        return _envelope("integrity_error", "The change conflicts with existing data.", http_status=409)

    if isinstance(exc, OperationalError) and _sqlstate(exc) == SQLSTATE_LOCK_NOT_AVAILABLE:
        return _envelope(
            "resource_busy",
            "Another user is changing this record right now. Reload and try again.",
            http_status=status.HTTP_409_CONFLICT,
        )

    if isinstance(exc, DjangoValidationError):
        exc = drf_exceptions.ValidationError(detail=exc.message_dict if hasattr(exc, "error_dict") else exc.messages)
    elif isinstance(exc, Http404):
        exc = drf_exceptions.NotFound()  # generic message: never reveal another tenant's records
    elif isinstance(exc, DjangoPermissionDenied):
        exc = drf_exceptions.PermissionDenied()

    # 3. Everything DRF already understands (auth, 404, throttling, validation...)
    response = drf_exception_handler(exc, context)
    if response is None:
        return None  # let Django return a 500 (and log it)

    if isinstance(exc, drf_exceptions.ValidationError):
        code, message, details = "validation_error", "The request data is invalid.", response.data
    else:
        detail = response.data.get("detail", "") if isinstance(response.data, dict) else response.data
        code = getattr(exc, "default_code", "error")
        if isinstance(exc, drf_exceptions.APIException):
            codes = exc.get_codes()
            if isinstance(codes, str):
                code = codes
        message, details = str(detail), {}
    response.data = {"error": {"code": code, "message": message, "details": details}}
    return response
