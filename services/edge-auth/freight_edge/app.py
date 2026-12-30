"""Internal ASGI endpoints used by Traefik, Consul and Prometheus."""

import asyncio
import re
from contextlib import asynccontextmanager
from uuid import uuid4

from freight_platform.errors import PlatformError
from freight_platform.jwt import JwksCache
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import Config
from .registration import make_registrar
from .verification import UserVerifier, invalid_token

CORRELATION = "X-Correlation-Id"


def correlation_id(request):
    values = request.headers.getlist(CORRELATION)
    if len(values) == 1 and re.fullmatch(r"[\x21-\x7e]{1,128}", values[0]):
        return values[0]
    return str(uuid4())


def bearer(request):
    headers = request.headers.getlist("Authorization")
    if len(headers) != 1:
        raise invalid_token()
    match = re.fullmatch(
        r"Bearer +([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)",
        headers[0],
        flags=re.IGNORECASE | re.ASCII,
    )
    if not match:
        raise invalid_token()
    return match[1]


def error_response(error, correlation, **extra):
    body = error.as_dict() | {"correlationId": correlation} | extra
    return JSONResponse(body, status_code=error.status_code, headers={CORRELATION: correlation})


async def refresh_keys(keys, stop):
    # A known kid would otherwise remain cached after the issuer retires it.
    while not stop.is_set():
        await asyncio.to_thread(keys.initialize, attempts=1)
        try:
            await asyncio.wait_for(stop.wait(), timeout=30)
        except TimeoutError:
            continue


def create_app(config=None, *, keys=None, registrar=None):
    config = config or Config.load()
    keys = keys or JwksCache(config.jwks_url, unavailable_code="AUTH_UNAVAILABLE")
    verifier = UserVerifier(keys)
    registry = CollectorRegistry()
    requests = Counter(
        "edge_auth_requests_total", "ForwardAuth results", ["result"], registry=registry
    )
    latency = Histogram(
        "edge_auth_request_duration_seconds", "Verification latency", registry=registry
    )
    age = Gauge(
        "edge_auth_jwks_age_seconds", "Seconds since JWKS refresh, -1 if cold", registry=registry
    )

    def key_age():
        seconds = keys.age_seconds()
        return -1 if seconds is None else seconds

    age.set_function(key_age)

    @asynccontextmanager
    async def lifespan(app):
        app.state.stopping = False
        service = registrar or await asyncio.to_thread(make_registrar, config)
        service.start()
        stop = asyncio.Event()
        warmup = asyncio.create_task(refresh_keys(keys, stop))
        try:
            yield
        finally:
            app.state.stopping = True
            stop.set()
            await asyncio.to_thread(service.stop)
            await warmup

    def verify(request):
        # Starlette dispatches synchronous endpoints to its worker pool.
        correlation = correlation_id(request)
        with latency.time():
            try:
                user, role = verifier.verify(bearer(request))
            except PlatformError as exc:
                requests.labels("unavailable" if exc.status_code == 503 else "denied").inc()
                return error_response(exc, correlation)
        requests.labels("accepted").inc()
        return Response(
            headers={
                "X-User-Id": user,
                "X-User-Roles": role,
                CORRELATION: correlation,
            }
        )

    async def health(request):
        return JSONResponse({"status": "ok"})

    async def ready(request):
        # A cold replica must be reachable to return the structured 503 itself.
        if request.app.state.stopping:
            return JSONResponse({"status": "not_ready"}, status_code=503)
        return JSONResponse({"status": "ready"})

    async def metrics(request):
        return Response(generate_latest(registry), headers={"Content-Type": CONTENT_TYPE_LATEST})

    async def degraded(request):
        error = PlatformError("DELAYED", "Shipment tracking is temporarily unavailable", 503)
        return error_response(error, correlation_id(request), tracking="DELAYED")

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/verify", verify),
            Route("/health", health),
            Route("/ready", ready),
            Route("/metrics", metrics),
            Route("/degraded/shipments/{id}", degraded),
        ],
    )
