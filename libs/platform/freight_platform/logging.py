"""JSON server and outbound-call logging following LLD section 8.12."""

import json
import logging
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4

from freight_platform.correlation import get_correlation_id, get_request_context

_factory_lock = Lock()
_CONTEXT_ATTRIBUTE = "_freight_platform_context"


def _snapshot(request, correlation_id, duration=None):
    return {
        "correlationId": correlation_id,
        "caller": getattr(request, "caller", None),
        "method": getattr(request, "method", None),
        "route": getattr(getattr(request, "resolver_match", None), "route", None),
        "durationMs": duration,
    }


class _DjangoRequestContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        request = getattr(record, "request", None)
        if request is not None and not getattr(record, _CONTEXT_ATTRIBUTE, None):
            setattr(
                record,
                _CONTEXT_ATTRIBUTE,
                _snapshot(request, getattr(request, "correlation_id", None) or str(uuid4())),
            )
        return True


def install_log_record_context() -> None:
    """Snapshot request metadata at record creation, including for queued logs."""
    with _factory_lock:
        # Django emits some request logs after middleware has returned. Logger
        # filters see `extra` fields, which are added after the record factory.
        logging.getLogger("django.request").addFilter(_django_request_filter)
        previous = logging.getLogRecordFactory()
        if getattr(previous, "_freight_platform_factory", False):
            return

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = previous(*args, **kwargs)
            context = get_request_context()
            snapshot = None
            if context:
                request = context.request
                snapshot = _snapshot(
                    request,
                    get_correlation_id(),
                    round((monotonic() - context.started) * 1000, 3),
                )
            setattr(record, _CONTEXT_ATTRIBUTE, snapshot)
            return record

        factory._freight_platform_factory = True
        logging.setLogRecordFactory(factory)


_django_request_filter = _DjangoRequestContextFilter()


class JsonFormatter(logging.Formatter):
    """Emit the LLD fields. Unavailable request values are represented by null."""

    def __init__(self, *, service: str, instance: str) -> None:
        super().__init__()
        if not service or not instance:
            raise ValueError("service and instance are required")
        self.service = service
        self.instance = instance
        install_log_record_context()

    def format(self, record: logging.LogRecord) -> str:
        snapshot = getattr(record, _CONTEXT_ATTRIBUTE, None) or {}
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat().replace("+00:00", "Z"),
            "service": self.service,
            "instance": self.instance,
            "correlationId": snapshot.get("correlationId") or str(uuid4()),
            "caller": getattr(record, "caller", snapshot.get("caller")),
            "method": snapshot.get("method"),
            # Never fall back to request.path, which may contain sensitive identifiers.
            "route": snapshot.get("route"),
            "status": getattr(record, "status", getattr(record, "status_code", None)),
            "durationMs": getattr(record, "duration_ms", snapshot.get("durationMs")),
        }
        if getattr(record, "failure_category", None) in {"unroutable", "publication_failed"}:
            data["failureCategory"] = record.failure_category
            if type(getattr(record, "outbox_id", None)) is int:
                data["outboxId"] = record.outbox_id
        if getattr(record, "client_call", False):
            data["target"] = record.target
            data["attempts"] = record.attempts
        return json.dumps(data, ensure_ascii=False, default=str)


def log_client_call(
    logger: logging.Logger, *, target: str, attempts: int, duration_ms: float
) -> None:
    """Log an outbound call using the same schema and active correlation context."""
    logger.info(
        "Outbound client call",
        extra={
            "client_call": True,
            "target": target,
            "attempts": attempts,
            "duration_ms": duration_ms,
        },
    )
