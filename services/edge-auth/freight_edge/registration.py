"""One private HTTP listener per replica. No public Traefik tags."""

import socket
import time

from freight_platform.consul import ConsulClient, ConsulRegistrar


def resolve_address(hostname):
    for attempt in range(3):
        try:
            return socket.gethostbyname(hostname)
        except socket.gaierror:
            if attempt == 2:
                raise
            time.sleep(0.2)


def make_registrar(config):
    hostname = socket.gethostname()
    address = resolve_address(hostname)
    record = {
        "Name": "edge-auth",
        "ID": f"edge-auth-{hostname}",
        "Address": address,
        "Port": 8000,
        "Tags": [],
        "Check": {
            "HTTP": f"http://{address}:8000/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        },
    }
    return ConsulRegistrar(ConsulClient(config.consul_url), [record], reconcile_interval=1)
