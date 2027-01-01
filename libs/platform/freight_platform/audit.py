"""Transactional success auditing and independent failure auditing (LLD 3)."""

import json
import logging
import re
from functools import wraps
from uuid import UUID, uuid4

from django.db import DatabaseError, connections, transaction

from freight_platform.correlation import get_correlation_id

_logger = logging.getLogger("freight_platform.audit")

_ROLES = frozenset(
    {"SHIPPER", "TRUCK_OWNER", "BROKER", "CUSTOMS_AGENT", "FINANCE_OFFICER", "ADMIN", "SERVICE"}
)
_ACTION = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z")
_RESOURCE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


def _uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _resource_id(value):
    """Preserve text identifiers without accepting arbitrary objects or control characters."""
    if isinstance(value, str | UUID) or type(value) is int:
        text = str(value)
        if text and len(text) <= 512 and text.isprintable():
            return text
    return None


def _request(request):
    return getattr(request, "_request", request)


def actor_identity(request):
    """Use the authenticated principal, never gateway-supplied identity headers."""
    user = getattr(_request(request), "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return None, None
    role = getattr(user, "role", None)
    safe_role = role if isinstance(role, str) and role in _ROLES else None
    return _uuid(getattr(user, "pk", None)), safe_role


def audit_action(action: str, resource_type: str, *, resource_kwarg: str | None = None):
    """Label a Django view or DRF view class for failure auditing."""
    if not _ACTION.fullmatch(action) or not _RESOURCE.fullmatch(resource_type):
        raise ValueError("Invalid audit action or resource type")

    def decorate(view):
        view._platform_audit_action = (action, resource_type, resource_kwarg)
        return view

    return decorate


def set_audit_resource(request, resource_id, *, on_behalf_of=None):
    """Supply a newly created resource ID or a verified on-behalf-of owner ID."""
    raw = _request(request)
    raw._platform_audit_resource = _resource_id(resource_id)
    raw._platform_audit_owner = _uuid(on_behalf_of)


def _action_for(view, method):
    cls = getattr(view, "cls", None) or getattr(view, "view_class", None)
    if cls is not None:
        name = (getattr(view, "actions", None) or {}).get(method.lower(), method.lower())
        handler = getattr(cls, name, None)
        return getattr(handler, "_platform_audit_action", None) or getattr(
            cls, "_platform_audit_action", None
        )
    return getattr(view, "_platform_audit_action", None)


def _insert(
    request,
    outcome,
    status,
    *,
    using,
    spec=None,
    use_resource_override=False,
    resource_override=None,
    detail_override=None,
):
    raw = _request(request)
    spec = spec or getattr(raw, "_platform_audit_spec", None)
    if spec is None:
        raise RuntimeError("Audit action is not configured for this view")
    action, resource_type, kwarg = spec
    if use_resource_override:
        resource = _resource_id(resource_override)
    else:
        resource = getattr(raw, "_platform_audit_resource", None)
        if resource is None and kwarg:
            match = getattr(raw, "resolver_match", None)
            resource = _resource_id(match.kwargs.get(kwarg)) if match else None
    if detail_override is not None:
        detail = detail_override
    else:
        owner = getattr(raw, "_platform_audit_owner", None)
        detail = {"onBehalfOf": str(owner)} if owner else {}
    actor_id, role = actor_identity(request)
    correlation = get_correlation_id() or getattr(raw, "correlation_id", None) or str(uuid4())
    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO audit_log (occurred_at, actor_id, actor_role, action, "
            "resource_type, resource_id, outcome, http_status, correlation_id, detail) "
            "VALUES (CURRENT_TIMESTAMP, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
            [
                str(actor_id) if actor_id else None,
                role,
                action,
                resource_type,
                str(resource) if resource else None,
                outcome,
                status,
                correlation,
                json.dumps(detail),
            ],
        )
    if connection.in_atomic_block:
        # Only mark recorded after the outermost transaction actually commits so
        # rollback or commit failure still allows AuditMiddleware to record FAILED.
        transaction.on_commit(lambda: setattr(raw, "_platform_audit_recorded", True), using=using)
    else:
        raw._platform_audit_recorded = True


def audit_success(request, status: int, *, using: str = "default", spec=None):
    """Insert a success record inside the same transaction as the business write."""
    if not connections[using].in_atomic_block:
        raise RuntimeError("Successful audit writes require a business transaction")
    if not 200 <= status < 300:
        raise ValueError("Successful audit requires a 2xx status")
    _insert(request, "SUCCESS", status, using=using, spec=spec)


def audit_replay(
    request,
    status: int,
    resource_id=None,
    *,
    using: str = "default",
    spec=None,
):
    """Insert a REPLAY record using the current correlation ID and original resource ID."""
    _insert(
        request,
        "REPLAY",
        status,
        using=using,
        spec=spec,
        use_resource_override=True,
        resource_override=resource_id,
        detail_override={},
    )


def audited(view=None, *, using: str = "default"):
    """Wrap a non-idempotent DRF handler and its success audit in one transaction."""

    def decorate(handler):
        @wraps(handler)
        def wrapped(self, request, *args, **kwargs):
            raw = _request(request)
            spec = getattr(raw, "_platform_audit_spec", None) or getattr(
                type(self), "_platform_audit_action", None
            )
            with transaction.atomic(using=using):
                response = handler(self, request, *args, **kwargs)
                if 200 <= response.status_code < 300:
                    audit_success(request, response.status_code, using=using, spec=spec)
                else:
                    transaction.set_rollback(True, using=using)
                return response

        return wrapped

    return decorate(view) if view is not None else decorate


class AuditMiddleware:
    """Record denied/failed mutations after the view transaction has ended."""

    def __init__(self, get_response):
        from django.conf import settings

        self.get_response = get_response
        self.using = getattr(settings, "FREIGHT_AUDIT_DATABASE_ALIAS", "default")

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method not in {"GET", "HEAD", "OPTIONS", "TRACE"}:
            spec = _action_for(view_func, request.method)
            request._platform_audit_spec = spec
            if spec and spec[2]:
                request._platform_audit_resource = _resource_id(view_kwargs.get(spec[2]))

    def _failure(self, request, status):
        if not getattr(request, "_platform_audit_spec", None):
            return
        connection = connections[self.using]
        if connection.in_atomic_block or not connection.get_autocommit():
            raise RuntimeError("Failure auditing requires a separate autocommit connection")
        try:
            _insert(
                request,
                "DENIED" if status in {401, 403} else "FAILED",
                status,
                using=self.using,
            )
        except DatabaseError:
            correlation = get_correlation_id() or getattr(request, "correlation_id", None)
            _logger.error(
                "Failure audit write failed during database error",
                extra={"correlation_id": correlation, "status": status},
            )

    def __call__(self, request):
        try:
            response = self.get_response(request)
        except Exception:
            self._failure(request, 500)
            raise
        if response.status_code >= 400 and not getattr(request, "_platform_audit_recorded", False):
            self._failure(request, response.status_code)
        return response
