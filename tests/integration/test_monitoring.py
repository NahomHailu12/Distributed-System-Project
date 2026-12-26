"""Validate the monitoring profiles and actual samples, not just HTTP reachability."""

import base64
import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROM = f"http://127.0.0.1:{os.getenv('FREIGHT_PROMETHEUS_PORT', '9090')}"
GRAFANA = f"http://127.0.0.1:{os.getenv('FREIGHT_GRAFANA_PORT', '3000')}"
PROJECT = os.getenv("FREIGHT_TEST_PROJECT", "")


@pytest.mark.req("T03")
@pytest.mark.parametrize("profile", ["obs", "full"])
def test_profile(profile):
    config = subprocess.check_output(
        [
            "docker",
            "compose",
            "-f",
            ROOT / "infra/compose/docker-compose.yml",
            "--profile",
            profile,
            "config",
            "--format",
            "json",
        ],
        text=True,
    )
    services = json.loads(config)["services"]
    assert {
        "stub",
        "traefik",
        "prometheus",
        "grafana",
        "cadvisor",
        "redis-exporter",
        "matching-exporter",
        "ledger-exporter",
        "auth-exporter",
        "events-exporter",
    } <= services.keys()
    assert all(p["host_ip"] == "127.0.0.1" for s in services.values() for p in s.get("ports", []))


def query(base, expression, headers=None):
    url = base + "/api/v1/query?" + urlencode({"query": expression})
    with urlopen(Request(url, headers=headers or {}), timeout=8) as response:
        return json.load(response)["data"]["result"]


@pytest.mark.skipif(os.getenv("FREIGHT_MONITORING") != "1", reason="Requires the full profile")
@pytest.mark.req("LLD-8.12")
def test_monitoring():
    deadline = time.monotonic() + 90
    expected = {
        "matching-exporter",
        "ledger-exporter",
        "auth-exporter",
        "events-exporter",
        "redis-exporter",
        "rabbitmq",
        "cadvisor",
        "stub",
    }
    while True:
        with urlopen(PROM + "/api/v1/targets", timeout=8) as response:
            targets = json.load(response)["data"]["activeTargets"]
        targets = [t for t in targets if t["scrapePool"] == "consul"]
        healthy = [t for t in targets if t["health"] == "up"]
        if expected <= {t["labels"]["service"] for t in healthy} and len(healthy) >= 9:
            break
        if time.monotonic() > deadline:
            break
        time.sleep(2)
    summary = [
        {
            "service": t["labels"]["service"],
            "address": t["scrapeUrl"],
            "health": t["health"],
            "error": t["lastError"],
        }
        for t in targets
    ]
    print(json.dumps(summary, indent=2))
    assert len({t["scrapeUrl"] for t in healthy}) >= 6
    assert expected <= {t["labels"]["service"] for t in healthy}
    assert len(query(PROM, "freight_stub_requests_total")) == 2
    assert len(query(PROM, "pg_up == 1")) == 4
    assert query(PROM, "redis_up == 1")
    assert query(PROM, "rabbitmq_build_info")
    assert len(query(PROM, 'container_memory_usage_bytes{name=~"' + PROJECT + '-stub-.*"}')) == 2
    password = (ROOT / "run/secrets/grafana.secret").read_text().strip()
    auth = base64.b64encode(f"admin:{password}".encode()).decode()
    base = GRAFANA + "/api/datasources/proxy/uid/freight-prometheus"
    assert len(query(base, "freight_stub_requests_total", {"Authorization": "Basic " + auth})) == 2
