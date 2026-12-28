"""Public/internal listener separation and JWT audience enforcement (LLD 4.2, 8.6)."""

import posixpath
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any, Protocol

from freight_platform.config import PlatformSettings
from freight_platform.errors import PlatformError

__all__ = [
    "INTERNAL_AUDIENCE",
    "INTERNAL_LISTENER",
    "INTERNAL_ROUTE_PREFIX",
    "LAB_ROUTE_PREFIX",
    "PUBLIC_AUDIENCE",
    "PUBLIC_LISTENER",
    "PUBLIC_ROUTE_PREFIX",
    "DrainGateProtocol",
    "ListenerGuard",
    "ListenerSpec",
    "TokenVerifierProtocol",
    "build_listener_specs",
    "extract_bearer_token",
    "make_listener_middleware",
]

PUBLIC_LISTENER = "public"
INTERNAL_LISTENER = "internal"
PUBLIC_AUDIENCE = "freight-api"
INTERNAL_AUDIENCE = "freight-internal"
PUBLIC_ROUTE_PREFIX = "/api/v1/"
INTERNAL_ROUTE_PREFIX = "/internal/v1/"
LAB_ROUTE_PREFIX = "/_lab/"
PROBE_PATHS = frozenset({"/health", "/ready"})


class TokenVerifierProtocol(Protocol):
    """Minimal interface satisfied by ``freight_platform.jwt.TokenVerifier``."""

    audience: str

    def verify(self, token: str) -> dict[str, Any]: ...


class DrainGateProtocol(Protocol):
    """Minimal interface satisfied by ``freight_platform.lifecycle.RequestDrainGate``."""

    def try_enter(self) -> bool: ...

    def exit(self) -> None: ...


@dataclass(frozen=True)
class ListenerSpec:
    """Declarative boundary configuration for one HTTP listener."""

    name: str
    port: int
    audience: str
    route_prefix: str


def build_listener_specs(
    settings: PlatformSettings,
    *,
    public_port: int | None = None,
    internal_port: int | None = None,
) -> tuple[ListenerSpec, ListenerSpec]:
    """Build public (8000 / freight-api) and internal (9000 / freight-internal) specs."""
    pub_port = settings.stub_port if public_port is None else public_port
    int_port = settings.stub_internal_port if internal_port is None else internal_port
    if isinstance(pub_port, bool) or not isinstance(pub_port, int) or not 1 <= pub_port <= 65535:
        raise ValueError("public_port must be an integer from 1 to 65535")
    if isinstance(int_port, bool) or not isinstance(int_port, int) or not 1 <= int_port <= 65535:
        raise ValueError("internal_port must be an integer from 1 to 65535")
    if pub_port == int_port:
        raise ValueError("public_port and internal_port must differ")
    return (
        ListenerSpec(
            name=PUBLIC_LISTENER,
            port=pub_port,
            audience=PUBLIC_AUDIENCE,
            route_prefix=PUBLIC_ROUTE_PREFIX,
        ),
        ListenerSpec(
            name=INTERNAL_LISTENER,
            port=int_port,
            audience=INTERNAL_AUDIENCE,
            route_prefix=INTERNAL_ROUTE_PREFIX,
        ),
    )


def extract_bearer_token(authorization_header: str | None) -> str:
    """Extract a bearer token or raise a 401 PlatformError."""
    if not isinstance(authorization_header, str):
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
    parts = authorization_header.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
    return parts[1]


def _normalize_path(path: str) -> str | None:
    """Normalize a request path safely, rejecting traversal/backslashes/NUL bytes."""
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path or "\\" in path:
        return None
    raw = path.split("?", 1)[0]
    if "//" in raw or any(seg == ".." for seg in raw.split("/")):
        return None
    normalized = posixpath.normpath(raw)
    if raw.endswith("/") and normalized != "/":
        normalized += "/"
    return normalized


class ListenerGuard:
    """Enforce route separation, JWT audience, and caller authorization on one listener."""

    def __init__(
        self,
        spec: ListenerSpec,
        verifier: TokenVerifierProtocol,
        *,
        freight_env: str = "production",
        lab_enabled: bool = False,
        allowed_callers: Collection[str] | None = None,
    ) -> None:
        if spec.name not in {PUBLIC_LISTENER, INTERNAL_LISTENER}:
            raise ValueError("spec.name must be 'public' or 'internal'")
        if verifier.audience != spec.audience:
            raise ValueError(
                f"Verifier audience {verifier.audience!r} does not match "
                f"listener {spec.name!r} audience {spec.audience!r}"
            )
        if lab_enabled and (spec.name != PUBLIC_LISTENER or freight_env != "lab"):
            raise ValueError("/_lab/ routes are allowed only on the public listener in lab env")
        self.spec = spec
        self.verifier = verifier
        self.freight_env = freight_env
        self.lab_enabled = lab_enabled
        self.allowed_callers = frozenset(allowed_callers) if allowed_callers is not None else None

    def _is_route_allowed(self, normalized: str) -> bool:
        if normalized in PROBE_PATHS:
            return True
        if self.spec.name == PUBLIC_LISTENER:
            if normalized == "/internal" or normalized.startswith("/internal/"):
                return False
            if normalized.startswith(PUBLIC_ROUTE_PREFIX):
                return True
            if self.lab_enabled and normalized.startswith(LAB_ROUTE_PREFIX):
                return True
            return False
        # Internal listener: only /internal/v1/... (plus /health and /ready).
        return normalized.startswith(INTERNAL_ROUTE_PREFIX)

    def check_request(
        self,
        path: str,
        authorization_header: str | None = None,
    ) -> dict[str, Any] | None:
        """Validate listener route boundary, token audience, and caller permission.

        Returns verified JWT claims for API routes, or ``None`` for unauthenticated
        probe routes (``/health`` and ``/ready``).
        """
        normalized = _normalize_path(path)
        if normalized is None or not self._is_route_allowed(normalized):
            raise PlatformError("NOT_FOUND", "Route not found on this listener", 404)
        if normalized in PROBE_PATHS:
            return None

        token = extract_bearer_token(authorization_header)
        claims = self.verifier.verify(token)

        if self.spec.name == INTERNAL_LISTENER and self.allowed_callers is not None:
            roles = claims.get("roles")
            subject = claims.get("sub")
            if roles != ["SERVICE"] or subject not in self.allowed_callers:
                raise PlatformError(
                    "FORBIDDEN",
                    "Caller is not authorized for this internal operation",
                    403,
                )
        return claims


def make_listener_middleware(
    guard: ListenerGuard,
    *,
    drain_gate: DrainGateProtocol | None = None,
) -> Callable[..., Any]:
    """Build a Django middleware enforcing ``guard`` and optional request draining.

    When ``drain_gate`` is supplied, non-probe requests are admitted via
    ``try_enter()`` and always released via ``exit()`` in a ``finally`` block.
    Requests arriving after shutdown begins receive HTTP 503 without being
    counted as in-flight. Probe routes (``/health``, ``/ready``) stay reachable
    so orchestrators and Consul observe liveness and readiness HTTP 503.
    """

    def middleware_factory(get_response: Callable[..., Any]) -> Callable[..., Any]:
        def middleware(request: Any) -> Any:
            try:
                claims = guard.check_request(
                    request.path,
                    request.headers.get("Authorization"),
                )
            except PlatformError as exc:
                return exc.to_json_response()

            request.token_claims = claims
            if drain_gate is None or claims is None:
                return get_response(request)

            if not drain_gate.try_enter():
                return PlatformError(
                    "SERVICE_UNAVAILABLE",
                    "Service is shutting down",
                    503,
                ).to_json_response()
            try:
                return get_response(request)
            finally:
                drain_gate.exit()

        return middleware

    return middleware_factory
