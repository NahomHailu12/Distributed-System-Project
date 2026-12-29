"""Django liveness and readiness endpoints for the service's own database."""

from collections.abc import Callable
from threading import Event
from typing import Any

from django.http import JsonResponse
from django.urls import path
from django.views.decorators.http import require_safe


class ShutdownState:
    """A process-local shutdown flag set by the server's shutdown hook."""

    def __init__(self) -> None:
        self._event = Event()

    def begin_shutdown(self) -> None:
        self._event.set()

    @property
    def is_shutting_down(self) -> bool:
        return self._event.is_set()


def check_database() -> bool:
    """Check the service's default Django database connection."""
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        return cursor.fetchone() == (1,)


@require_safe
def health(request: Any) -> JsonResponse:
    """Report process liveness without contacting dependencies."""
    return JsonResponse({"status": "ok"})


def make_ready_view(
    shutdown: ShutdownState,
    database_check: Callable[[], bool] = check_database,
    *,
    version: str | None = None,
    config_version: str | None = None,
    instance: str | None = None,
) -> Callable[..., JsonResponse]:
    """Build a readiness view that checks only the service's own database.

    When ``version``, ``config_version``, or ``instance`` are provided, they are
    included in the response body alongside ``status`` (LLD 8.10). Omitting them
    preserves the minimal T02 response body.
    """

    def _payload(status: str) -> dict[str, str]:
        body = {"status": status}
        if version is not None:
            body["VERSION"] = version
        if config_version is not None:
            body["CONFIG_VERSION"] = config_version
        if instance is not None:
            body["instance"] = instance
        return body

    @require_safe
    def ready(request: Any) -> JsonResponse:
        if shutdown.is_shutting_down:
            return JsonResponse(_payload("not_ready"), status=503)
        try:
            database_ready = database_check() is True
        except Exception:
            # Do not expose connection details in the response.
            database_ready = False
        if not database_ready or shutdown.is_shutting_down:
            return JsonResponse(_payload("not_ready"), status=503)
        return JsonResponse(_payload("ready"))

    return ready


def health_urlpatterns(
    shutdown: ShutdownState,
    database_check: Callable[[], bool] = check_database,
    *,
    version: str | None = None,
    config_version: str | None = None,
    instance: str | None = None,
) -> list[Any]:
    """Return URL patterns for /health and /ready for inclusion in a service."""
    return [
        path("health", health, name="health"),
        path(
            "ready",
            make_ready_view(
                shutdown,
                database_check,
                version=version,
                config_version=config_version,
                instance=instance,
            ),
            name="ready",
        ),
    ]
