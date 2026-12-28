"""Temporary T03 service and edge-auth stand-in. Run only on the lab network."""

import json
import os
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from uuid import uuid4

INSTANCE = socket.gethostname()
ADDRESS = socket.gethostbyname(INSTANCE)
PUBLIC = int(os.environ["INFRA_STUB_PORT"])
INTERNAL = int(os.environ["INFRA_STUB_INTERNAL_PORT"])
CONSUL = os.environ["INFRA_CONSUL_URL"]
EDGE = os.getenv("EDGE_AUTH_STUB") == "true"
LAB = os.getenv("FREIGHT_ENV") == "lab" and os.getenv("FREIGHT_LAB_STUBS") == "1"
STOP = threading.Event()
START = time.monotonic()
REQUESTS = 0
LOCK = threading.Lock()
ROUTES = {
    "matching": ("loads", "bids", "audit/matching"),
    "shipment": ("shipments", "audit/shipments"),
    "escrow": ("escrow", "settlements", "reconciliation", "audit/escrow"),
}


def registration(name, port):
    tags = []
    if name == "stub" and LAB:
        tags = [
            "freight.lab-stub",
            "traefik.enable=true",
            f"traefik.http.services.stub.loadbalancer.server.port={PUBLIC}",
        ]
        for router, prefixes in ROUTES.items():
            rule = " || ".join(f"PathPrefix(`/_lab/api/v1/{prefix}`)" for prefix in prefixes)
            tags.extend(
                [
                    f"traefik.http.routers.{router}.rule={rule}",
                    f"traefik.http.routers.{router}.service=stub",
                ]
            )
    return {
        "ID": f"{name}-{INSTANCE}",
        "Name": name,
        "Address": ADDRESS,
        "Port": port,
        "Tags": tags,
        "Check": {
            "HTTP": f"http://{ADDRESS}:{port}/ready",
            "Interval": os.environ["POLICY_CHECK_INTERVAL"],
            "Timeout": os.environ["POLICY_CHECK_TIMEOUT"],
            "DeregisterCriticalServiceAfter": os.environ["POLICY_DEREGISTER_AFTER"],
        },
    }


def consul_put(path, payload=None):
    data = json.dumps(payload).encode() if payload else None
    request = Request(f"{CONSUL}/v1/agent/service/{path}", data, method="PUT")
    with urlopen(request, timeout=2):
        pass


def register_until_stopped(services):
    while not STOP.is_set():
        try:
            with urlopen(f"{CONSUL}/v1/agent/services", timeout=2) as response:
                registered = json.load(response)
            for service in services:
                # Re-registering an existing HTTP check resets its passing status.
                if service["ID"] not in registered:
                    consul_put("register", service)
            STOP.wait(10)
        except OSError as error:
            print(f"Consul registration failed, retrying: {error}")
            STOP.wait(1)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global REQUESTS
        path = self.path.split("?", 1)[0]
        if path == "/metrics" and self.server.server_port == PUBLIC and not EDGE:
            body = (
                "# TYPE freight_stub_requests_total counter\n"
                f"freight_stub_requests_total {REQUESTS}\n"
                "# TYPE freight_stub_uptime_seconds gauge\n"
                f"freight_stub_uptime_seconds {time.monotonic() - START:.3f}\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if LAB and EDGE and path == "/verify":
            self.send_response(200)
            self.send_header("X-User-Id", "00000000-0000-4000-8000-000000000001")
            self.send_header("X-User-Roles", "SHIPPER")
            correlation = self.headers.get("X-Correlation-Id") or str(uuid4())
            self.send_header("X-Correlation-Id", correlation)
            self.end_headers()
            return

        port = self.server.server_port
        available = path in ("/health", "/ready") or (
            LAB
            and not EDGE
            and (
                (port == PUBLIC and path.startswith("/_lab/api/v1/"))
                or (port == INTERNAL and path.startswith("/internal/"))
            )
        )
        if not available:
            self.send_error(404)
            return
        if path.startswith("/_lab/api/v1/"):
            with LOCK:
                REQUESTS += 1
        body = json.dumps({"instance": INSTANCE, "port": port, "stub": True}).encode()
        self.send_response(503 if STOP.is_set() else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main():
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    services = []
    if not EDGE:
        services = [registration("stub", PUBLIC), registration("stub-internal", INTERNAL)]
    ports = [PUBLIC] if EDGE else [PUBLIC, INTERNAL]
    servers = [ThreadingHTTPServer(("", port), Handler) for port in ports]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    if services:
        register_until_stopped(services)
    else:
        STOP.wait()
    for service in services:
        try:
            consul_put(f"deregister/{service['ID']}")
        except OSError as error:
            print(f"Consul deregistration failed: {error}")
    for server in servers:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
