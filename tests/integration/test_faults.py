"""Measure routing from fault injection through Consul convergence and recovery."""

import json
import os
import ssl
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import pytest

PROJECT = os.getenv("FREIGHT_TEST_PROJECT", "")
ROOT = Path(__file__).resolve().parents[2]
CONSUL = f"http://127.0.0.1:{os.getenv('FREIGHT_CONSUL_PORT', '18500')}"
GATEWAY = f"https://127.0.0.1:{os.getenv('FREIGHT_HTTPS_PORT', '443')}/api/v1/loads"


def passing():
    with urlopen(CONSUL + "/v1/health/service/stub?passing=true", timeout=1) as response:
        return {entry["Service"]["ID"].removeprefix("stub-") for entry in json.load(response)}


def route(tls):
    with urlopen(GATEWAY, context=tls, timeout=1) as response:
        return json.load(response)["instance"]


def wait_for_pair(tls):
    until = time.monotonic() + 60
    while time.monotonic() < until:
        try:
            pair = passing()
            if len(pair) == 2 and {route(tls) for _ in range(4)} == pair:
                return pair
        except (OSError, URLError):
            pass
        time.sleep(0.3)
    pytest.fail("Both replicas must be passing and receiving traffic")


@pytest.mark.skipif(
    os.getenv("FREIGHT_FAULT_TESTS") != "1"
    or not (PROJECT == "freight-t03" or PROJECT.startswith("freight-t03-smoke-")),
    reason="Fault injection requires the isolated smoke project and lab UI",
)
@pytest.mark.req("T03")
@pytest.mark.parametrize(
    ("action", "restore", "limit"), [("kill", "start", 10), ("pause", "unpause", 5)]
)
def test_failover(action, restore, limit):
    tls = ssl.create_default_context(cafile=str(ROOT / "run/secrets/gateway.pem"))
    pair = wait_for_pair(tls)
    target = f"{PROJECT}-stub-1"
    victim = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.Config.Hostname}}", target], text=True
    ).strip()
    assert victim in pair
    survivor = pair - {victim}
    errors = 0
    consecutive = 0
    elapsed = None
    start = time.monotonic()
    try:
        subprocess.run(["docker", action, target], check=True, timeout=20, capture_output=True)
        while time.monotonic() - start < 20:
            try:
                routed = route(tls)
                if routed in survivor and passing() == survivor:
                    consecutive += 1
                    if consecutive == 3:
                        elapsed = time.monotonic() - start
                        break
                else:
                    consecutive = 0
            except (OSError, URLError):
                errors += 1
                consecutive = 0
            time.sleep(0.1)
    finally:
        recovery = time.monotonic()
        subprocess.run(["docker", restore, target], check=True, timeout=30, capture_output=True)
        wait_for_pair(tls)
        duration = time.monotonic() - recovery
        print(f"{action} converged={elapsed} seconds errors={errors} recovery={duration:.3f}s")
    assert elapsed is not None and elapsed <= limit, f"{action} exceeded {limit}s"
