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


def profile_services(profile, *options):
    config = subprocess.check_output(
        [
            "docker",
            "compose",
            *options,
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
    return json.loads(config)["services"]


@pytest.mark.req("T03")
@pytest.mark.parametrize("profile", ["obs", "full"])
def test_profile(profile):
    services = profile_services(profile)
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
    for service, config in services.items():
        assert config.get("restart", "no") == (
            "no" if service.endswith("-migrate") else "unless-stopped"
        )
    mounts = services["cadvisor"]["volumes"]
    assert all(m["read_only"] for m in mounts)
    assert not {"/", "/var/lib/docker", "/var/run"} & {m["source"] for m in mounts}
    assert "ALL" in services["cadvisor"]["cap_drop"]
    assert any("freight.lab-stub" in arg for arg in services["traefik"]["command"])


@pytest.mark.req("T03")
def test_cadvisor_socket_overrides(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FREIGHT_DOCKER_SOCKET=/run/custom/docker.sock\n"
        "FREIGHT_CONTAINERD_SOCKET=/run/custom/containerd.sock\n"
    )
    monkeypatch.delenv("FREIGHT_DOCKER_SOCKET", raising=False)
    monkeypatch.delenv("FREIGHT_CONTAINERD_SOCKET", raising=False)
    services = profile_services("full", "--env-file", env_file)
    mounts = {m["target"]: m for m in services["cadvisor"]["volumes"]}
    for target, source in {
        "/var/run/docker.sock": "/run/custom/docker.sock",
        "/run/containerd/containerd.sock": "/run/custom/containerd.sock",
    }.items():
        mount = mounts[target]
        assert mount["source"] == source
        assert mount["type"] == "bind" and mount["read_only"]
        # Some Compose versions omit false options from the rendered JSON.
        assert mount.get("bind", {}).get("create_host_path", False) is False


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
        "edge-auth",
    }
    while True:
        with urlopen(PROM + "/api/v1/targets", timeout=8) as response:
            targets = json.load(response)["data"]["activeTargets"]
        targets = [t for t in targets if t["scrapePool"] == "consul"]
        healthy = [t for t in targets if t["health"] == "up"]
        if (
            expected <= {t["labels"]["service"] for t in healthy}
            and len(healthy) >= 12
            and len(query(PROM, "pg_up == 1")) == 4
        ):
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
    assert len(query(PROM, "freight_stub_requests_total")) == 3
    assert len(query(PROM, 'jwks_age_seconds{service="edge-auth"}')) == 2
    assert len(query(PROM, "pg_up == 1")) == 4
    assert query(PROM, "redis_up == 1")
    assert query(PROM, "rabbitmq_build_info")
    # A healthy scrape can precede cAdvisor's first sample for a new container.
    deadline = time.monotonic() + 30
    while True:
        samples = query(PROM, 'container_memory_usage_bytes{name=~"' + PROJECT + '-stub-[1-3]"}')
        if len(samples) == 3 or time.monotonic() >= deadline:
            break
        time.sleep(1)
    if len(samples) != 3:
        raw = subprocess.check_output(
            [
                "docker",
                "exec",
                f"{PROJECT}-stub-1",
                "python",
                "-c",
                "from urllib.request import urlopen; "
                "lines = urlopen('http://cadvisor:8080/metrics', timeout=5).read().splitlines(); "
                "print(sorted({line.split(b'{')[0].split(b' ')[0].decode() for line in lines "
                "if line.startswith(b'container_')}))",
            ],
            text=True,
        )
        print("cAdvisor metric names", raw)
        print("Prometheus cAdvisor series", query(PROM, 'count({job="consul",service="cadvisor"})'))
        summary = [
            (s["metric"].get("id"), s["metric"].get("name"))
            for s in query(PROM, "container_memory_usage_bytes")
        ]
        print("cAdvisor memory series (id, name)", summary)
        subprocess.run(["docker", "logs", "--tail", "12", f"{PROJECT}-cadvisor-1"], check=False)
    assert {s["metric"]["name"] for s in samples} == {
        f"{PROJECT}-stub-1",
        f"{PROJECT}-stub-2",
        f"{PROJECT}-stub-3",
    }
    assert all(float(s["value"][1]) > 0 for s in samples)
    for sample in samples:
        print(f'cAdvisor {sample["metric"]["name"]} memory: {sample["value"][1]} bytes')
    password = (ROOT / "run/secrets/grafana.secret").read_text().strip()
    auth = base64.b64encode(f"admin:{password}".encode()).decode()
    base = GRAFANA + "/api/datasources/proxy/uid/freight-prometheus"
    assert len(query(base, "freight_stub_requests_total", {"Authorization": "Basic " + auth})) == 3
    with urlopen(PROM + "/api/v1/rules", timeout=8) as response:
        rules = json.load(response)["data"]["groups"]
    assert any(rule["name"] == "MissingFreightTarget" for group in rules for rule in group["rules"])


@pytest.mark.skipif(
    os.getenv("FREIGHT_MONITORING") != "1" or not PROJECT.startswith("freight-t03-smoke-"),
    reason="Requires isolated full-profile smoke project",
)
@pytest.mark.req("LLD-8.6")
def test_registry_recovers_after_consul_restart():
    consul = f"http://127.0.0.1:{os.environ['FREIGHT_CONSUL_PORT']}"
    container = f"{PROJECT}-consul-1"
    registrar = f"{PROJECT}-register-exporters-1"

    def started(name):
        return subprocess.check_output(["docker", "inspect", "-f", "{{.State.StartedAt}}", name])

    def targets():
        with urlopen(PROM + "/api/v1/targets", timeout=4) as response:
            return {
                item["labels"]["instance"]
                for item in json.load(response)["data"]["activeTargets"]
                if item["scrapePool"] == "consul" and item["health"] == "up"
            }

    expected = targets()
    assert len(expected) == 12
    before = started(container)
    registrar_start = started(registrar)
    subprocess.run(["docker", "restart", container], timeout=30, check=True)
    assert started(container) != before
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            with urlopen(consul + "/v1/agent/services", timeout=3) as response:
                registered = json.load(response)
            if expected <= registered.keys() and targets() == expected:
                assert started(registrar) == registrar_start
                print("Consul restored all twelve targets without restarting the registrar")
                return
        except OSError:
            pass
        time.sleep(1)
    pytest.fail("Consul did not recover the original exporter and stub registrations")
