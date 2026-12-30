"""T05 live checks for a private, disposable Compose project on a trusted Linux host."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import auth_smoke as lab

RETRY_WINDOW = 5
PROFILE = lab.PROFILE


def inside(index, code, data=b"", *args):
    return lab.compose(
        "exec", "-T", "--index", str(index), "edge-auth", "python", "-c", code, *args, stdin=data
    )


def passing():
    return json.loads(
        inside(
            1,
            """
import json, urllib.request
url = "http://consul:8500/v1/health/service/edge-auth?passing=true"
with urllib.request.urlopen(url, timeout=3) as response:
    print(json.dumps(sorted(row["Service"]["ID"] for row in json.load(response))))
""",
        )
    )


def wait_for_pair():
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            ids = passing()
            if len(ids) == 2:
                return ids
        except (OSError, subprocess.CalledProcessError):
            pass
        time.sleep(1)
    raise AssertionError("Both edge-auth replicas must be passing in Consul")


def probe(index, token="", path="/verify"):
    return json.loads(
        inside(
            index,
            """
import json, sys, urllib.error, urllib.request
request = urllib.request.Request("http://127.0.0.1:8000" + sys.argv[1])
token = sys.stdin.read()
if token:
    request.add_header("Authorization", "Bearer " + token)
try:
    with urllib.request.urlopen(request, timeout=5) as response:
        print(json.dumps([response.status, response.headers.get("X-User-Roles")]))
except urllib.error.HTTPError as error:
    body = json.load(error)
    assert body["correlationId"] == error.headers["X-Correlation-Id"]
    print(json.dumps([error.code, body["error"], body.get("tracking")]))
""",
            token.encode(),
            path,
        )
    )


def denied_count():
    return sum(
        float(
            inside(
                index,
                """
import urllib.request
with urllib.request.urlopen("http://127.0.0.1:8000/metrics", timeout=2) as response:
    print(sum(float(line.split()[-1]) for line in response.read().decode().splitlines()
              if line.startswith('edge_auth_requests_total{result="denied"}')))
""",
            )
        )
        for index in (1, 2)
    )


def wait_for_keys(token):
    # The issuer can become reachable after the initial JWKS fetch.
    deadline = time.monotonic() + 65
    while time.monotonic() < deadline:
        results = [probe(index, token) for index in (1, 2)]
        if all(result == [200, "SHIPPER"] for result in results):
            return
        assert all(result[0] in (200, 503) for result in results)
        time.sleep(1)
    raise AssertionError("Both edge-auth replicas must verify the user token")


def verify_gateway():
    for path in (lab.JWKS, lab.DISCOVERY):
        assert lab.request(path)[0] == 200
    for path in ("/verify", "/health", "/ready", "/metrics", "/degraded/shipments/123"):
        assert lab.request(path)[0] == 404
    count = denied_count()
    assert lab.request(PROFILE)[0] == 401
    assert denied_count() == count + 1
    status, body, _ = lab.request(lab.TOKEN, lab.grant("shipper"))
    assert status == 200
    token = body["accessToken"]
    wait_for_keys(token)
    status, profile, headers = lab.request(
        PROFILE,
        token=token,
        headers={
            "X-User-Id": str(uuid4()),
            "X-User-Roles": "ADMIN",
            "X-Correlation-Id": "edge-test",
        },
    )
    assert status == 200 and profile["role"] == "SHIPPER"
    assert headers["X-Correlation-Id"] == "edge-test"
    assert lab.request(PROFILE, token=token)[2]["X-Correlation-Id"]
    status, service, _ = lab.request(lab.TOKEN, lab.grant("matching-service", service=True))
    assert status == 200 and lab.request(PROFILE, token=service["accessToken"])[0] == 401
    start = time.monotonic()
    assert probe(1, path="/degraded/shipments/123") == [503, "DELAYED", "DELAYED"]
    elapsed = time.monotonic() - start
    assert elapsed < 1
    print(f"Gateway 401/200, identity, correlation and degraded tracking ({elapsed:.3f}s): PASS")
    return token


def verify_outage(token):
    # A fresh token proves that the public key is cached independently of the identity.
    status, body, _ = lab.request(lab.TOKEN, lab.grant("shipper"))
    assert status == 200 and body["accessToken"] != token
    fresh = body["accessToken"]
    lab.compose("stop", "auth-service")
    try:
        assert not lab.compose("ps", "-q", "auth-service")
        for index in (1, 2):
            assert probe(index, fresh) == [200, "SHIPPER"]
        lab.compose("restart", "edge-auth")
        wait_for_pair()
        for index in (1, 2):
            assert probe(index, token) == [503, "AUTH_UNAVAILABLE", None]
    finally:
        lab.compose("start", "auth-service")
    lab.wait_ready()
    wait_for_keys(token)
    print("Warm and cold Auth outage and recovery: PASS")


def verify_failover(token):
    victim = lab.compose("ps", "-q", "edge-auth").splitlines()[0]
    errors = []
    successes = 0
    lab.run("docker", "update", "--restart=no", victim)
    with ThreadPoolExecutor(max_workers=1) as pool:
        start = time.monotonic()
        fault = pool.submit(lab.run, "docker", "kill", victim)
        try:
            while time.monotonic() - start < RETRY_WINDOW + 5:
                elapsed = time.monotonic() - start
                try:
                    status = lab.request(PROFILE, token=token)[0]
                except OSError:
                    status = 0
                if status != 200:
                    errors.append((elapsed, status))
                elif elapsed >= RETRY_WINDOW:
                    successes += 1
                time.sleep(0.1)
            fault.result()
        finally:
            lab.run("docker", "update", "--restart=unless-stopped", victim)
            lab.run("docker", "start", victim)
            wait_for_pair()
    print(f"Edge kill: {len(errors)} errors, {successes} successes after {RETRY_WINDOW}s")
    assert successes and all(elapsed < RETRY_WINDOW for elapsed, _ in errors)


def main():
    os.chdir(lab.ROOT)
    os.environ.update(
        FREIGHT_ENV="lab",
        FREIGHT_LAB_STUBS="0",
        FREIGHT_HTTP_PORT="28080",
        FREIGHT_HTTPS_PORT="28443",
        AUTH_PUBLIC_ORIGIN=lab.ORIGIN,
        AUTH_UID=str(os.getuid()),
        AUTH_GID=str(os.getgid()),
    )
    os.umask(0o077)
    lab.PROJECT = "freight-t05-" + uuid4().hex[:8]
    lab.COMPOSE[lab.COMPOSE.index("-p") + 1] = lab.PROJECT
    lab.COMPOSE.extend(["-f", "infra/compose/edge-auth.yml"])
    lab.run(sys.executable, "scripts/prepare_core.py")
    lab.run(sys.executable, "scripts/prepare_auth.py")
    try:
        lab.compose("build", "auth-schema", "edge-auth")
        lab.compose(
            "up", "-d", "--wait", "--wait-timeout", "120", "auth-service", "edge-auth", "traefik"
        )
        lab.wait_ready()
        ids = wait_for_pair()
        print("Passing edge replicas", ids)
        lab.seed()
        token = verify_gateway()
        lab.compose("restart", "consul")
        assert wait_for_pair() == ids
        lab.wait_ready()
        verify_outage(token)
        verify_failover(token)
        assert token not in lab.compose("logs", "--no-color", "edge-auth")
    finally:
        lab.compose("down")


if __name__ == "__main__":
    main()
