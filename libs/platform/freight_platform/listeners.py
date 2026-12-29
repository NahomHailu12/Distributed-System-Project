"""Public/internal listener separation and JWT audience enforcement (LLD 4.2, 8.6)."""

import asyncio
import logging
import posixpath
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import cache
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

logger = logging.getLogger(__name__)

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
        roles = claims.get("roles")
        subject = claims.get("sub")

        if self.spec.name == INTERNAL_LISTENER:
            if roles != ["SERVICE"]:
                raise PlatformError(
                    "FORBIDDEN",
                    "Caller is not authorized for this internal operation",
                    403,
                )
            if self.allowed_callers is not None and subject not in self.allowed_callers:
                raise PlatformError(
                    "FORBIDDEN",
                    "Caller is not authorized for this internal operation",
                    403,
                )
        elif roles == ["SERVICE"]:
            raise PlatformError(
                "FORBIDDEN",
                "Service tokens are not authorized on the public listener",
                403,
            )
        return claims


class _DrainedAsyncResponseMixin:
    async def __aiter__(self):
        iterator = self._iterator
        try:
            async for chunk in iterator:
                yield self.make_bytes(chunk)
        finally:
            await self.aclose()

    async def aclose(self):
        try:
            try:
                await self._platform_drain_close_wrapper()
            finally:
                close_next = getattr(super(), "aclose", None)
                if close_next is not None:
                    await close_next()
                else:
                    await self._platform_drain_close_original()
        finally:
            self._platform_drain_release()


@cache
def _drained_async_response_type(response_type: type) -> type:
    return type(f"Drained{response_type.__name__}", (_DrainedAsyncResponseMixin, response_type), {})


def _retain_gate_for_stream(response: Any, release: Callable[[], None]) -> None:
    """Keep a drain-gate slot held until a streaming response finishes or closes."""
    closers = getattr(response, "_resource_closers", None)

    if getattr(response, "is_async", False):
        original_iterator = response._iterator
        original_content = response.streaming_content
        wrapper_closed = False
        original_closed = False

        async def close_wrapper_async() -> None:
            nonlocal wrapper_closed
            if wrapper_closed:
                return
            wrapper_closed = True
            wrapper_iter = response._iterator
            aclose = getattr(wrapper_iter, "aclose", None)
            if aclose is not None:
                await aclose()

        async def close_original_async() -> None:
            nonlocal original_closed
            if original_closed:
                return
            original_closed = True
            aclose = getattr(original_iterator, "aclose", None)
            if aclose is not None:
                await aclose()

        async def async_stream():
            iterator = aiter(original_content)
            try:
                async for chunk in iterator:
                    yield chunk
            finally:
                try:
                    try:
                        aclose = getattr(iterator, "aclose", None)
                        if aclose is not None:
                            await aclose()
                    finally:
                        await close_original_async()
                finally:
                    release()

        def close_stream_sync() -> None:
            if wrapper_closed and original_closed:
                release()
                return
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                try:
                    asyncio.run(response.aclose())
                finally:
                    release()
            else:
                # Never block a running event loop or release the drain gate before
                # async cleanup completes.
                try:
                    task = loop.create_task(response.aclose())
                except RuntimeError as exc:
                    logger.warning("Could not schedule async streaming cleanup: %s", exc)
                    release()
                else:

                    def _on_cleanup_done(done_task: asyncio.Task[Any]) -> None:
                        try:
                            exc = done_task.exception()
                        except asyncio.CancelledError:
                            exc = None
                        if exc is not None:
                            logger.warning("Async streaming cleanup failed: %s", exc)
                        release()

                    task.add_done_callback(_on_cleanup_done)
                    response._platform_drain_close_task = task

        if isinstance(closers, list):
            closers.append(close_stream_sync)

        response.streaming_content = async_stream()
        response._platform_drain_close_wrapper = close_wrapper_async
        response._platform_drain_close_original = close_original_async
        response._platform_drain_release = release
        response.__class__ = _drained_async_response_type(type(response))
    else:
        if isinstance(closers, list):
            closers.append(release)
        original_content = response.streaming_content

        def sync_stream():
            iterator = iter(original_content)
            try:
                # Keep explicit loop: yield from closes iterator before finally,
                # which would double-close it on generator close().
                for chunk in iterator:  # noqa: UP028
                    yield chunk
            finally:
                try:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        close()
                finally:
                    release()

        response.streaming_content = sync_stream()


def make_listener_middleware(
    guard: ListenerGuard,
    *,
    drain_gate: DrainGateProtocol | None = None,
) -> Callable[..., Any]:
    """Build a Django middleware enforcing ``guard`` and optional request draining.

    When ``drain_gate`` is supplied, non-probe requests are admitted via
    ``try_enter()`` and released exactly once via ``exit()``. Streaming
    responses keep their in-flight slot until the stream completes, errors, or
    is closed/cancelled. Probe routes (``/health``, ``/ready``) stay reachable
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

            released = False
            release_lock = threading.Lock()

            def release() -> None:
                nonlocal released
                with release_lock:
                    if released:
                        return
                    released = True
                drain_gate.exit()

            try:
                response = get_response(request)
            except BaseException:
                release()
                raise

            if getattr(response, "streaming", False):
                _retain_gate_for_stream(response, release)
                return response

            release()
            return response

        return middleware

    return middleware_factory
