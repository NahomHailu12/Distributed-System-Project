"""Supervise Gunicorn and the single Consul registration for this replica."""

import json
import os
import signal
import socket
import subprocess
import sys
from threading import Event
from urllib.request import Request, urlopen

from django.core.management import execute_from_command_line

SERVICE = "auth-service"
PORT = 8000
ROUTES = {
    "auth-token": "Method(`POST`) && Path(`/api/v1/auth/token`)",
    "auth-session": "Method(`POST`) && (Path(`/api/v1/auth/refresh`) || "
    "Path(`/api/v1/auth/logout`))",
    "auth-read": "Method(`GET`) && (Path(`/api/v1/users/me`) || Path(`/.well-known/jwks.json`) || "
    "Path(`/.well-known/openid-configuration`))",
}


def registration(hostname, address):
    tags = [
        "freight.auth",
        "traefik.enable=true",
        f"traefik.http.services.{SERVICE}.loadbalancer.server.port={PORT}",
        "traefik.http.routers.auth-token.middlewares=sensitive-default@file",
    ]
    for router, rule in ROUTES.items():
        prefix = f"traefik.http.routers.{router}"
        tags.extend(
            [
                f"{prefix}.rule={rule}",
                f"{prefix}.service={SERVICE}",
                f"{prefix}.entrypoints=websecure",
            ]
        )
    return {
        "Name": SERVICE,
        "ID": f"{SERVICE}-{hostname}",
        "Address": address,
        "Port": PORT,
        "Tags": tags,
        "Check": {
            "HTTP": f"http://{address}:{PORT}/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        },
    }


def synchronize(agent, record):
    with urlopen(f"{agent}/services", timeout=2) as response:
        services = json.load(response)
    if record["ID"] not in services:
        request = Request(f"{agent}/service/register", json.dumps(record).encode(), method="PUT")
        with urlopen(request, timeout=2):
            pass


def supervise(agent, record, process, stop):
    delay = 1
    try:
        while not stop.is_set() and process.poll() is None:
            try:
                synchronize(agent, record)
                delay = 1
            except (OSError, ValueError):
                delay = min(delay * 2, 5)
            stop.wait(delay)
    finally:
        try:
            request = Request(f"{agent}/service/deregister/{record['ID']}", method="PUT")
            with urlopen(request, timeout=2):
                pass
        except OSError:
            pass
        finally:
            if process.poll() is None:
                process.terminate()
            return_code = process.wait(timeout=35)
    return return_code


def main():
    hostname = socket.gethostname()
    address = socket.gethostbyname(hostname)
    record = registration(hostname, address)
    agent = os.environ["INFRA_CONSUL_URL"].rstrip("/") + "/v1/agent"
    os.environ["AUTH_INSTANCE"] = record["ID"]
    os.environ["DJANGO_SETTINGS_MODULE"] = "freight_auth.settings"
    execute_from_command_line(["manage.py", "register_signing_key"])
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "freight_auth.wsgi:application",
            "--bind",
            f"0.0.0.0:{PORT}",
            "--worker-class",
            "gthread",
            "--workers",
            "4",
            "--threads",
            "5",
            "--graceful-timeout",
            "30",
        ]
    )
    return supervise(agent, record, process, stop)


if __name__ == "__main__":
    sys.exit(main())
