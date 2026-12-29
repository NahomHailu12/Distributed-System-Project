"""T26 stub service and edge-auth stand-in built on freight_platform."""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen
from uuid import uuid4

from freight_platform.config import ConfigurationError, PlatformSettings, load_secret
from freight_platform.consul import ConsulClient, ConsulRegistrar, build_service_registrations
from freight_platform.errors import PlatformError
from freight_platform.jwt import JwksCache, TokenVerifier
from freight_platform.lifecycle import (
    DEFAULT_DRAIN_TIMEOUT,
    DEFAULT_PRE_DRAIN_WAIT,
    RequestDrainGate,
    SharedShutdownState,
    build_role_lifecycle,
    clear_shutdown_flag,
    validate_process_role,
)
from freight_platform.listeners import (
    INTERNAL_AUDIENCE,
    PUBLIC_AUDIENCE,
    ListenerGuard,
    build_listener_specs,
)

logger = logging.getLogger("freight_stub")

ROUTES = {
    "matching": ("loads", "bids", "audit/matching"),
    "shipment": ("shipments", "audit/shipments"),
    "escrow": ("escrow", "settlements", "reconciliation", "audit/escrow"),
}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a non-negative number") from exc
    if value < 0:
        raise ConfigurationError(f"{name} must be a non-negative number")
    return value


def _build_lab_tags(public_port: int, lab: bool) -> list[str]:
    if not lab:
        return []
    tags = [
        "freight.lab-stub",
        "traefik.enable=true",
        f"traefik.http.services.stub.loadbalancer.server.port={public_port}",
    ]
    for router, prefixes in ROUTES.items():
        rule = " || ".join(f"PathPrefix(`/_lab/api/v1/{prefix}`)" for prefix in prefixes)
        tags.extend(
            [
                f"traefik.http.routers.{router}.rule={rule}",
                f"traefik.http.routers.{router}.service=stub",
            ]
        )
    return tags


def _fetch_jwks_from_file(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _fetch_jwks_from_url(url: str) -> dict[str, Any]:
    with urlopen(url, timeout=3) as response:
        body = response.read(1_048_577)
    if len(body) > 1_048_576:
        raise ValueError("JWKS response too large")
    return json.loads(body)


def _check_stub_database(host: str, db_name: str, user: str, password: str) -> bool:
    import psycopg2

    conn = psycopg2.connect(
        host=host,
        dbname=db_name,
        user=user,
        password=password,
        connect_timeout=2,
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone() == (1,)
    finally:
        conn.close()


def _resolve_address(hostname: str) -> str:
    """Resolve container hostname to an IPv4 address; never fall back to loopback."""
    last_error: OSError | None = None
    for attempt in range(3):
        try:
            return socket.gethostbyname(hostname)
        except OSError as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.2)
    logger.error("Could not resolve hostname %s after 3 attempts: %s", hostname, last_error)
    raise ConfigurationError(
        f"Could not resolve container hostname {hostname!r} for Consul registration"
    ) from None


def _validate_explicit_address(value: str) -> str:
    if not value or value != value.strip() or any(ch.isspace() for ch in value):
        raise ConfigurationError("FREIGHT_ADDRESS must be a nonempty IP address or hostname")
    if value in {"0.0.0.0", "::"}:
        raise ConfigurationError("FREIGHT_ADDRESS must not be a wildcard bind address")
    if "://" in value or "/" in value:
        raise ConfigurationError("FREIGHT_ADDRESS must not include a scheme or path")
    return value


def _make_runtime(
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    settings = PlatformSettings.load(env)
    hostname = socket.gethostname()
    instance = env.get("FREIGHT_INSTANCE") or hostname
    if "FREIGHT_ADDRESS" in env:
        address = _validate_explicit_address(env["FREIGHT_ADDRESS"])
    else:
        address = _resolve_address(hostname)
    edge = env.get("EDGE_AUTH_STUB") == "true"
    lab = settings.freight_env == "lab" and env.get("FREIGHT_LAB_STUBS") == "1"
    version = env.get("VERSION", "0.2.0")
    config_version = env.get("CONFIG_VERSION", "dev")
    flag_path = env.get("FREIGHT_SHUTDOWN_FLAG") or f"/tmp/freight-shutdown-{instance}.flag"
    pre_drain_wait = _env_float("FREIGHT_PRE_DRAIN_WAIT", DEFAULT_PRE_DRAIN_WAIT)
    drain_timeout = _env_float("FREIGHT_DRAIN_TIMEOUT", DEFAULT_DRAIN_TIMEOUT)

    db_host = env.get("STUB_DB_HOST", "")
    db_name = env.get("STUB_DB_NAME", "matching_db")
    db_user = env.get("STUB_DB_USER", "postgres")
    db_password = ""
    if db_host and env.get("POSTGRES_PASSWORD_FILE"):
        db_password = load_secret("POSTGRES_PASSWORD", env).reveal()

    def db_ready() -> bool:
        if not db_host:
            return True
        return _check_stub_database(db_host, db_name, db_user, db_password)

    jwks_file = env.get("FREIGHT_JWKS_FILE", "")
    jwks_url = env.get("FREIGHT_JWKS_URL", "http://edge-auth:8000/.well-known/jwks.json")
    if jwks_file:
        cache = JwksCache(jwks_file, fetch=_fetch_jwks_from_file)
    else:
        cache = JwksCache(jwks_url, fetch=_fetch_jwks_from_url)

    public_spec, internal_spec = build_listener_specs(settings)
    public_guard = ListenerGuard(
        public_spec,
        TokenVerifier(cache, audience=PUBLIC_AUDIENCE),
        freight_env=settings.freight_env,
        lab_enabled=lab,
    )
    internal_guard = ListenerGuard(
        internal_spec,
        TokenVerifier(cache, audience=INTERNAL_AUDIENCE),
        freight_env=settings.freight_env,
        lab_enabled=False,
    )

    return {
        "settings": settings,
        "instance": instance,
        "address": address,
        "edge": edge,
        "lab": lab,
        "version": version,
        "config_version": config_version,
        "flag_path": flag_path,
        "pre_drain_wait": pre_drain_wait,
        "drain_timeout": drain_timeout,
        "db_ready": db_ready,
        "public_spec": public_spec,
        "internal_spec": internal_spec,
        "public_guard": public_guard,
        "internal_guard": internal_guard,
        "started": time.monotonic(),
        "requests": 0,
        "lock": threading.Lock(),
    }


def _make_handler(
    runtime: dict[str, Any],
    shutdown_state: SharedShutdownState,
    gate: RequestDrainGate,
    *,
    is_internal: bool,
) -> type[BaseHTTPRequestHandler]:
    guard: ListenerGuard = runtime["internal_guard"] if is_internal else runtime["public_guard"]
    instance: str = runtime["instance"]
    version: str = runtime["version"]
    config_version: str = runtime["config_version"]
    edge: bool = runtime["edge"]
    lab: bool = runtime["lab"]
    db_ready = runtime["db_ready"]
    started: float = runtime["started"]
    lock: threading.Lock = runtime["lock"]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            logger.info("%s - %s", self.address_string(), format % args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path
            port = self.server.server_port

            if path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            if path == "/ready":
                if shutdown_state.is_shutting_down:
                    self._send_json(
                        503,
                        {
                            "status": "not_ready",
                            "VERSION": version,
                            "CONFIG_VERSION": config_version,
                            "instance": instance,
                        },
                    )
                    return
                try:
                    ok = db_ready() is True
                except Exception:
                    ok = False
                if not ok or shutdown_state.is_shutting_down:
                    self._send_json(
                        503,
                        {
                            "status": "not_ready",
                            "VERSION": version,
                            "CONFIG_VERSION": config_version,
                            "instance": instance,
                        },
                    )
                    return
                self._send_json(
                    200,
                    {
                        "status": "ready",
                        "VERSION": version,
                        "CONFIG_VERSION": config_version,
                        "instance": instance,
                    },
                )
                return

            if path == "/metrics" and not is_internal and not edge:
                with lock:
                    req_count = runtime["requests"]
                body = (
                    "# TYPE freight_stub_requests_total counter\n"
                    f"freight_stub_requests_total {req_count}\n"
                    "# TYPE freight_stub_uptime_seconds gauge\n"
                    f"freight_stub_uptime_seconds {time.monotonic() - started:.3f}\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if lab and edge and not is_internal and path == "/verify":
                self.send_response(200)
                self.send_header("X-User-Id", "00000000-0000-4000-8000-000000000001")
                self.send_header("X-User-Roles", "SHIPPER")
                correlation = self.headers.get("X-Correlation-Id") or str(uuid4())
                self.send_header("X-Correlation-Id", correlation)
                self.end_headers()
                return

            if edge:
                self._send_json(404, {"error": "NOT_FOUND", "message": "Route not found"})
                return

            # Lab-only /_lab/api/v1/ routes bypass ForwardAuth for T03 smoke checks.
            if lab and not is_internal and path.startswith("/_lab/api/v1/"):
                if not gate.try_enter():
                    self._send_json(
                        503,
                        {"error": "SERVICE_UNAVAILABLE", "message": "Service is shutting down"},
                    )
                    return
                try:
                    params = parse_qs(parsed.query)
                    if "_sleep" in params:
                        try:
                            delay = min(max(float(params["_sleep"][0]), 0.0), 10.0)
                        except ValueError:
                            delay = 0.0
                        if delay > 0:
                            logger.info(
                                "slow_request_entered instance=%s path=%s delay=%.2f",
                                instance,
                                path,
                                delay,
                            )
                            time.sleep(delay)
                    with lock:
                        runtime["requests"] += 1
                    self._send_json(
                        200,
                        {
                            "instance": instance,
                            "port": port,
                            "stub": True,
                            "VERSION": version,
                            "CONFIG_VERSION": config_version,
                        },
                    )
                finally:
                    gate.exit()
                return

            # Enforced public/internal listener routes with real RS256 JWT verification.
            try:
                claims = guard.check_request(path, self.headers.get("Authorization"))
            except PlatformError as exc:
                self._send_json(exc.status_code, exc.as_dict())
                return

            if not gate.try_enter():
                self._send_json(
                    503,
                    {"error": "SERVICE_UNAVAILABLE", "message": "Service is shutting down"},
                )
                return
            try:
                params = parse_qs(parsed.query)
                if "_sleep" in params:
                    try:
                        delay = min(max(float(params["_sleep"][0]), 0.0), 10.0)
                    except ValueError:
                        delay = 0.0
                    if delay > 0:
                        time.sleep(delay)
                with lock:
                    runtime["requests"] += 1
                self._send_json(
                    200,
                    {
                        "instance": instance,
                        "port": port,
                        "stub": True,
                        "sub": claims.get("sub") if claims else None,
                        "roles": claims.get("roles") if claims else None,
                        "VERSION": version,
                        "CONFIG_VERSION": config_version,
                    },
                )
            finally:
                gate.exit()

    return Handler


def _run_web(runtime: dict[str, Any]) -> int:
    settings: PlatformSettings = runtime["settings"]
    edge: bool = runtime["edge"]
    lab: bool = runtime["lab"]
    instance: str = runtime["instance"]
    address: str = runtime["address"]
    flag_path: str = runtime["flag_path"]
    public_spec = runtime["public_spec"]
    internal_spec = runtime["internal_spec"]

    clear_shutdown_flag(flag_path)
    shutdown_state = SharedShutdownState(flag_path)
    gate = RequestDrainGate(shutdown_state)

    registrar: ConsulRegistrar | None = None
    if not edge:
        services = build_service_registrations(
            settings,
            service_name="stub",
            instance=instance,
            address=address,
            public_port=public_spec.port,
            internal_port=internal_spec.port,
            public_tags=_build_lab_tags(public_spec.port, lab),
        )
        registrar = ConsulRegistrar(ConsulClient(settings.consul_url), services)

    coordinator = build_role_lifecycle(
        "web",
        shutdown_state,
        registrar=registrar,
        gate=gate,
        pre_drain_wait=runtime["pre_drain_wait"],
        drain_timeout=runtime["drain_timeout"],
    )
    restore_signals = coordinator.install_signal_handlers((signal.SIGTERM, signal.SIGINT))

    servers: list[ThreadingHTTPServer] = []
    try:
        pub_server = ThreadingHTTPServer(
            ("", public_spec.port),
            _make_handler(runtime, shutdown_state, gate, is_internal=False),
        )
        servers.append(pub_server)
        if not edge:
            int_server = ThreadingHTTPServer(
                ("", internal_spec.port),
                _make_handler(runtime, shutdown_state, gate, is_internal=True),
            )
            servers.append(int_server)

        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()

        if registrar is not None:
            # Never block startup while Consul is unavailable.
            registrar.start()

        while not shutdown_state.is_shutting_down:
            time.sleep(0.1)

        report = coordinator.shutdown()
        logger.info(
            "web shutdown complete drained=%s timed_out=%s registrar_stopped=%s remaining=%d",
            report.drained,
            report.timed_out,
            report.registrar_stopped,
            report.remaining_in_flight,
        )
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        restore_signals()
    return 0


def _run_worker(role: str, runtime: dict[str, Any]) -> int:
    flag_path: str = runtime["flag_path"]
    clear_shutdown_flag(flag_path)
    shutdown_state = SharedShutdownState(flag_path)
    coordinator = build_role_lifecycle(
        role,
        shutdown_state,
        pre_drain_wait=0.0,
        drain_timeout=runtime["drain_timeout"],
    )
    restore_signals = coordinator.install_signal_handlers((signal.SIGTERM, signal.SIGINT))
    logger.info("Started %s worker role (instance=%s)", role, runtime["instance"])
    try:
        while not shutdown_state.is_shutting_down:
            time.sleep(0.1)
        report = coordinator.shutdown()
        logger.info("%s worker shutdown complete steps=%s", role, report.steps)
    finally:
        restore_signals()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    args = sys.argv[1:] if argv is None else argv
    role_arg = args[0] if args else os.getenv("FREIGHT_PROCESS_ROLE", "web")
    try:
        role = validate_process_role(role_arg)
        runtime = _make_runtime()
    except (ConfigurationError, ValueError) as exc:
        logger.error("Invalid configuration: %s", exc)
        return 1

    if role == "web":
        return _run_web(runtime)
    return _run_worker(role, runtime)


if __name__ == "__main__":
    raise SystemExit(main())
