"""PostgreSQL-backed idempotency for JSON mutations (LLD 2.5 and 3)."""

import json
import logging
from collections.abc import Callable
from functools import wraps
from hashlib import sha256

from django.core.exceptions import PermissionDenied
from django.db import connections, transaction
from django.http import Http404

from freight_platform.audit import _request, _resource_id, actor_identity, audit_replay
from freight_platform.correlation import get_correlation_id
from freight_platform.errors import PlatformError

_logger = logging.getLogger("freight_platform.idempotency")


def request_body_digest(body) -> str:
    """Hash canonical JSON, independent of whitespace and object key order."""
    canonical = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return sha256(canonical).hexdigest()


def _error(request, code, message, status):
    from rest_framework.response import Response

    return Response(PlatformError(code, message, status).as_dict(), status=status)


def execute_idempotent(request, operation: Callable, *, using: str = "default", authorize=None):
    """Run a JSON operation once in the same PostgreSQL transaction as its key.

    Call after authentication and any nontransactional preflight. The operation
    must use the same database alias and return a DRF Response. The authorization
    callback must check current object access and return False or raise on denial.
    """
    from rest_framework.exceptions import APIException
    from rest_framework.renderers import JSONRenderer
    from rest_framework.response import Response

    actor_id, _ = actor_identity(request)
    if actor_id is None:
        return _error(request, "UNAUTHENTICATED", "Authentication required", 401)
    key = request.headers.get("Idempotency-Key", "")
    if not isinstance(key, str) or not 8 <= len(key) <= 64 or not key.isprintable():
        return _error(
            request, "INVALID_IDEMPOTENCY_KEY", "Idempotency-Key must be 8 to 64 characters", 400
        )
    content_type = (request.content_type or "").split(";", 1)[0].lower()
    if content_type and content_type != "application/json" and not content_type.endswith("+json"):
        return _error(request, "UNSUPPORTED_MEDIA_TYPE", "A JSON body is required", 415)
    try:
        digest = request_body_digest(request.data)
    except (TypeError, ValueError):
        return _error(request, "VALIDATION_ERROR", "A valid JSON body is required", 400)

    path = request.path
    method = request.method
    replay = None
    with transaction.atomic(using=using):
        if authorize is not None and authorize(request) is False:
            return _error(request, "PERMISSION_DENIED", "Permission denied", 403)
        with connections[using].cursor() as cursor:
            # PostgreSQL waits on the unique index for an uncommitted duplicate.
            # A concurrent purge can remove a conflicting row before the SELECT.
            for _ in range(3):
                cursor.execute(
                    "INSERT INTO idempotency_keys "
                    "(actor_id, key, request_method, request_path, request_sha, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (actor_id, key) DO NOTHING RETURNING key",
                    [str(actor_id), key, method, path, digest],
                )
                if cursor.fetchone() is not None:
                    break
                cursor.execute(
                    "SELECT request_sha, request_method, request_path, status_code, response, "
                    "resource_id FROM idempotency_keys WHERE actor_id = %s AND key = %s",
                    [str(actor_id), key],
                )
                row = cursor.fetchone()
                if row is None:
                    continue
                if len(row) == 5:
                    stored_sha, stored_method, stored_path, status, body = row
                    stored_resource_id = None
                else:
                    (
                        stored_sha,
                        stored_method,
                        stored_path,
                        status,
                        body,
                        stored_resource_id,
                    ) = row
                if (stored_sha, stored_method, stored_path) != (digest, method, path):
                    return _error(
                        request,
                        "IDEMPOTENCY_MISMATCH",
                        "Idempotency key reused for a different request",
                        422,
                    )
                if status is None:
                    raise RuntimeError("Incomplete committed idempotency record")
                if authorize is None:
                    # The operation may contain object-level checks. Never replay
                    # its response without an explicit current authorization check.
                    return _error(request, "PERMISSION_DENIED", "Permission denied", 403)
                # The unique-index conflict may have waited for another transaction.
                if authorize(request) is False:
                    return _error(request, "PERMISSION_DENIED", "Permission denied", 403)
                # Django's PostgreSQL backend may return JSONB as text.
                if isinstance(body, str):
                    body = json.loads(body)
                if stored_resource_id is None and isinstance(body, dict):
                    stored_resource_id = _resource_id(body.get("id"))
                replay = (status, body, stored_resource_id)
                break
            else:
                raise RuntimeError("Idempotency record changed concurrently")

        if replay is None:
            # A failed operation must not leave partial business writes behind.
            try:
                with transaction.atomic(using=using):
                    response = operation()
                    if not isinstance(response, Response):
                        raise TypeError("Idempotent operations must return a DRF Response")
                    if response.status_code >= 400:
                        transaction.set_rollback(True, using=using)
            except PlatformError as error:
                # PR 1 business errors must be replayable after rolling back writes.
                response = Response(error.as_dict(), status=error.status_code)
            except (APIException, Http404, PermissionDenied) as error:
                from freight_platform.errors import drf_exception_handler

                # DRF's handler may mark ATOMIC_REQUESTS transactions for rollback.
                # Confine that flag to a savepoint so the replay record can be saved.
                with transaction.atomic(using=using):
                    response = drf_exception_handler(error, {})
            if response.status_code >= 500:
                # A transient server failure can be retried with the same key.
                transaction.set_rollback(True, using=using)
                return response
            encoded = JSONRenderer().render(response.data)
            body = json.loads(encoded) if encoded else None
            raw = _request(request)
            saved_resource_id = getattr(raw, "_platform_audit_resource", None)
            if saved_resource_id is None and isinstance(body, dict):
                saved_resource_id = _resource_id(body.get("id"))
            with connections[using].cursor() as cursor:
                cursor.execute(
                    "UPDATE idempotency_keys "
                    "SET status_code = %s, response = %s::jsonb, resource_id = %s "
                    "WHERE actor_id = %s AND key = %s",
                    [
                        response.status_code,
                        json.dumps(body),
                        str(saved_resource_id) if saved_resource_id else None,
                        str(actor_id),
                        key,
                    ],
                )
            return response

    # Run the REPLAY audit in its own top-level transaction after the lookup
    # transaction has exited so both insert and commit failures return 503.
    status, body, stored_resource_id = replay
    raw = _request(request)
    spec = getattr(raw, "_platform_audit_spec", None)
    if spec is not None:
        try:
            with transaction.atomic(using=using):
                audit_replay(request, status, stored_resource_id, using=using, spec=spec)
        except Exception:
            if getattr(raw, "_platform_audit_resource", None) is None and stored_resource_id:
                raw._platform_audit_resource = _resource_id(stored_resource_id)
            correlation = get_correlation_id() or getattr(raw, "correlation_id", None)
            _logger.error(
                "Replay audit write failed",
                extra={"correlation_id": correlation, "status": status},
            )
            return _error(request, "AUDIT_UNAVAILABLE", "Audit logging unavailable", 503)
    if status >= 400 and isinstance(body, dict) and "correlationId" in body:
        correlation_id = get_correlation_id()
        if correlation_id is not None:
            body = {**body, "correlationId": correlation_id}
    return Response(body, status=status)


def idempotent(view=None, *, using: str = "default", authorize=None):
    """Decorate a DRF handler whose business work belongs in one transaction."""

    def decorate(handler):
        @wraps(handler)
        def wrapped(self, request, *args, **kwargs):
            return execute_idempotent(
                request,
                lambda: handler(self, request, *args, **kwargs),
                using=using,
                authorize=(
                    (lambda req: authorize(req, *args, **kwargs)) if authorize is not None else None
                ),
            )

        return wrapped

    return decorate(view) if view is not None else decorate


def purge_expired_idempotency(*, using: str = "default") -> int:
    """Delete records older than 24 hours; call from the service's hourly job."""
    with connections[using].cursor() as cursor:
        cursor.execute(
            "DELETE FROM idempotency_keys "
            "WHERE created_at < CURRENT_TIMESTAMP - INTERVAL '24 hours'"
        )
        return cursor.rowcount
