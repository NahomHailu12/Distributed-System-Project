"""Consul public/internal service registration with background retries (LLD 8.6)."""

import copy
import json
import logging
import re
import threading
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, Protocol
from urllib.parse import quote
from urllib.request import Request, urlopen

from freight_platform.config import PlatformSettings

__all__ = [
    "ConsulAgentClient",
    "ConsulClient",
    "ConsulRegistrar",
    "build_service_registrations",
    "format_consul_duration",
]

logger = logging.getLogger(__name__)

_SERVICE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*\Z")


def format_consul_duration(duration: timedelta) -> str:
    """Format a positive timedelta as a Consul duration string (h, m, s, or ms)."""
    total_ms = (duration.days * 86_400 + duration.seconds) * 1000 + duration.microseconds // 1000
    if total_ms <= 0:
        raise ValueError("Consul check durations must be positive")
    if total_ms % 3_600_000 == 0:
        return f"{total_ms // 3_600_000}h"
    if total_ms % 60_000 == 0:
        return f"{total_ms // 60_000}m"
    if total_ms % 1_000 == 0:
        return f"{total_ms // 1_000}s"
    return f"{total_ms}ms"


def _registration_matches(existing: dict[str, Any], desired: dict[str, Any]) -> bool:
    """Compare fields returned by Consul /v1/agent/services against the desired payload.

    Reconciliation detects service metadata drift (``Service``, ``Address``,
    ``Port``, ``Tags``) only. Consul's ``/v1/agent/services`` endpoint does not
    include ``Check`` definitions; consistent with LLD §8.10 (no hot reload),
    changes to health-check configuration require service/container recreation.
    """
    existing_tags = list(existing.get("Tags") or [])
    return (
        existing.get("Service") == desired["Name"]
        and existing.get("Address") == desired["Address"]
        and existing.get("Port") == desired["Port"]
        and existing_tags == desired["Tags"]
    )


def _validate_port(port: int, label: str) -> None:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"{label} must be an integer from 1 to 65535")


def build_service_registrations(
    settings: PlatformSettings,
    *,
    service_name: str,
    instance: str,
    address: str,
    public_port: int | None = None,
    internal_port: int | None = None,
    public_tags: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Build Consul registration payloads for public and internal service listeners.

    The public service ``<service_name>`` receives Traefik enable/port tags plus
    any caller-supplied ``public_tags``. The internal service
    ``<service_name>-internal`` never receives Traefik tags.
    """
    if not isinstance(service_name, str) or not _SERVICE_NAME.fullmatch(service_name):
        raise ValueError("service_name must be a lowercase alphanumeric name with hyphens")
    if not isinstance(instance, str) or not instance or instance != instance.strip():
        raise ValueError("instance must be a nonempty value without surrounding whitespace")
    if not isinstance(address, str) or not address or address != address.strip():
        raise ValueError("address must be a nonempty value without surrounding whitespace")

    pub_port = settings.stub_port if public_port is None else public_port
    int_port = settings.stub_internal_port if internal_port is None else internal_port
    _validate_port(pub_port, "public_port")
    _validate_port(int_port, "internal_port")
    if pub_port == int_port:
        raise ValueError("public_port and internal_port must differ")

    interval = format_consul_duration(settings.check_interval)
    timeout = format_consul_duration(settings.check_timeout)
    deregister_after = format_consul_duration(settings.deregister_after)

    base_public_tags = [
        "traefik.enable=true",
        f"traefik.http.services.{service_name}.loadbalancer.server.port={pub_port}",
    ]
    merged_public_tags = list(dict.fromkeys([*base_public_tags, *public_tags]))

    def _entry(name: str, port: int, tags: list[str]) -> dict[str, Any]:
        return {
            "ID": f"{name}-{instance}",
            "Name": name,
            "Address": address,
            "Port": port,
            "Tags": tags,
            "Check": {
                "HTTP": f"http://{address}:{port}/ready",
                "Interval": interval,
                "Timeout": timeout,
                "DeregisterCriticalServiceAfter": deregister_after,
            },
        }

    return [
        _entry(service_name, pub_port, merged_public_tags),
        _entry(f"{service_name}-internal", int_port, []),
    ]


class ConsulAgentClient(Protocol):
    """Minimal Consul agent HTTP interface used by ``ConsulRegistrar``."""

    def list_services(self) -> dict[str, Any]: ...

    def register(self, payload: dict[str, Any]) -> None: ...

    def deregister(self, service_id: str) -> None: ...


class ConsulClient:
    """Standard-library HTTP client for the local Consul agent."""

    def __init__(self, base_url: str, *, timeout: float = 2.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def list_services(self) -> dict[str, Any]:
        request = Request(f"{self.base_url}/v1/agent/services", method="GET")
        with urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        if not isinstance(data, dict):
            raise ValueError("Consul agent services response must be a JSON object")
        return data

    def register(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        request = Request(
            f"{self.base_url}/v1/agent/service/register",
            data=body,
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urlopen(request, timeout=self.timeout):
            pass

    def deregister(self, service_id: str) -> None:
        safe_id = quote(service_id, safe="")
        request = Request(
            f"{self.base_url}/v1/agent/service/deregister/{safe_id}",
            method="PUT",
        )
        with urlopen(request, timeout=self.timeout):
            pass


class ConsulRegistrar:
    """Register services in a background thread and retry while Consul is unavailable."""

    def __init__(
        self,
        client: ConsulAgentClient,
        services: Sequence[dict[str, Any]],
        *,
        reconcile_interval: float = 10.0,
        retry_delay: float = 1.0,
    ) -> None:
        if reconcile_interval <= 0 or retry_delay <= 0:
            raise ValueError("reconcile_interval and retry_delay must be positive")
        self._client = client
        self._services = copy.deepcopy(list(services))
        self._reconcile_interval = reconcile_interval
        self._retry_delay = retry_delay
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._register_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        """Return True while the background reconciliation thread is alive."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def reconcile_once(self) -> bool:
        """Ensure each configured service matches Consul without resetting unchanged checks."""
        if self._stop.is_set():
            return False
        try:
            registered = self._client.list_services()
        except (OSError, ValueError) as exc:
            logger.warning("Consul registration failed, retrying: %s", exc)
            return False

        all_ok = True
        for service in self._services:
            if self._stop.is_set():
                return False
            existing = registered.get(service["ID"])
            if isinstance(existing, dict) and _registration_matches(existing, service):
                continue
            try:
                with self._register_lock:
                    if self._stop.is_set():
                        return False
                    self._client.register(service)
            except (OSError, ValueError) as exc:
                logger.warning("Consul registration failed for %s: %s", service["ID"], exc)
                all_ok = False
        return all_ok

    def start(self) -> None:
        """Start background reconciliation without blocking application startup."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="consul-registrar",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            ok = self.reconcile_once()
            delay = self._reconcile_interval if ok else self._retry_delay
            self._stop.wait(delay)

    def deregister_all(self) -> dict[str, bool]:
        """Attempt to deregister every managed service ID, isolating individual errors."""
        results: dict[str, bool] = {}
        for service in self._services:
            service_id = service["ID"]
            try:
                self._client.deregister(service_id)
                results[service_id] = True
            except (OSError, ValueError) as exc:
                logger.warning("Consul deregistration failed for %s: %s", service_id, exc)
                results[service_id] = False
        return results

    def stop(self, *, deregister: bool = True, join_timeout: float = 5.0) -> dict[str, bool]:
        """Stop the background thread and optionally deregister managed services."""
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=join_timeout)
            if thread.is_alive():
                logger.warning(
                    "Consul registrar thread is still alive after %.2fs; shutdown is incomplete",
                    join_timeout,
                )
        if deregister:
            return self.deregister_all()
        return {}
