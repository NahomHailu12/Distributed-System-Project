"""Register lab exporters with the local Consul agent."""

import json
import time
from urllib.request import Request, urlopen

EXPORTERS = {
    "matching-exporter": 9187,
    "events-exporter": 9187,
    "ledger-exporter": 9187,
    "auth-exporter": 9187,
    "redis-exporter": 9121,
    "rabbitmq": 15692,
    "cadvisor": 8080,
}


def reconcile():
    with urlopen("http://consul:8500/v1/agent/services", timeout=5) as response:
        registered = json.load(response)
    for name, port in EXPORTERS.items():
        if name in registered:
            continue
        service = {
            "ID": name,
            "Name": name,
            "Address": name,
            "Port": port,
            "Check": {
                "HTTP": f"http://{name}:{port}/metrics",
                "Interval": "10s",
                "Timeout": "5s",
            },
        }
        request = Request(
            "http://consul:8500/v1/agent/service/register",
            data=json.dumps(service).encode(),
            method="PUT",
        )
        with urlopen(request, timeout=10):
            pass


def main():
    while True:
        try:
            reconcile()
        except OSError as error:
            print(f"Consul unavailable, retrying: {error}")
        time.sleep(3)


if __name__ == "__main__":
    main()
