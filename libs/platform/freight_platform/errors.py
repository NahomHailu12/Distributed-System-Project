"""Platform errors and optional Django/DRF response adapters."""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from freight_platform.correlation import get_correlation_id

_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*\Z")


class PlatformError(Exception):
    """An expected service error safe to expose to API clients."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        if not isinstance(code, str) or not _ERROR_CODE.fullmatch(code):
            raise ValueError("code must be UPPER_SNAKE_CASE")
        if not isinstance(message, str) or not message:
            raise ValueError("message must be a non-empty string")
        if (
            isinstance(status_code, bool)
            or not isinstance(status_code, int)
            or not 400 <= status_code <= 599
        ):
            raise ValueError("status_code must be an HTTP error status")
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self._fallback_correlation_id = str(uuid4())

    def as_dict(self) -> dict[str, Any]:
        """Return the LLD section 2.3 response body."""
        return {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "status": self.status_code,
            "error": self.code,
            "correlationId": get_correlation_id() or self._fallback_correlation_id,
            "message": self.message,
        }

    def to_json_response(self) -> Any:
        """Build a Django response without requiring Django for the core class."""
        from django.http import JsonResponse

        return JsonResponse(self.as_dict(), status=self.status_code)


def _message_from_details(details: Any) -> str:
    if isinstance(details, Mapping):
        return "; ".join(f"{key}: {_message_from_details(value)}" for key, value in details.items())
    if isinstance(details, list | tuple):
        return "; ".join(_message_from_details(value) for value in details)
    return str(details)


def drf_exception_handler(exc: Exception, context: dict[str, Any]) -> Any:
    """Normalize handled DRF errors while retaining DRF's status and headers."""
    from rest_framework.exceptions import ValidationError
    from rest_framework.response import Response
    from rest_framework.views import exception_handler, set_rollback

    if isinstance(exc, PlatformError):
        set_rollback()
        return Response(exc.as_dict(), status=exc.status_code)
    response = exception_handler(exc, context)
    if response is None:
        return None
    if isinstance(exc, ValidationError):
        code = "VALIDATION_ERROR"
    else:
        get_codes = getattr(exc, "get_codes", None)
        raw_code = get_codes() if callable(get_codes) else getattr(exc, "default_code", None)
        if not isinstance(raw_code, str):
            raw_code = f"HTTP_{response.status_code}"
        code = re.sub(r"[^A-Z0-9]+", "_", raw_code.upper()).strip("_")
        if not code or not code[0].isalpha():
            code = f"HTTP_{response.status_code}"
    details = response.data
    if isinstance(details, Mapping) and set(details) == {"detail"}:
        details = details["detail"]
    message = _message_from_details(details) or "Request failed"
    response.data = PlatformError(code, message, response.status_code).as_dict()
    return response
