"""Register lab exporters with the local Consul agent."""

import json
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


def main():
    for name, port in EXPORTERS.items():
        service = {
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


if __name__ == "__main__":
    main()
