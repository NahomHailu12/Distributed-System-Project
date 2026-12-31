"""T12 acceptance checks through a real HTTPS listener."""

import ssl
import time
from uuid import UUID, uuid4

import httpx
import pytest

pytestmark = pytest.mark.req("T12")
ROOT = "/api/v1/"
SENSITIVE = ["loads/1/award", "escrow/holds", "escrow/wallets/me/topups", "settlements/1/resolve"]


@pytest.mark.parametrize(
    ("prefix", "target"),
    [
        ("auth/logout", "auth"),
        ("users/me", "auth"),
        ("audit/auth", "auth"),
        ("loads", "matching"),
        ("bids", "matching"),
        ("audit/matching", "matching"),
        ("shipments/1", "shipment-event"),
        ("audit/shipments", "shipment-event"),
        ("escrow", "escrow"),
        ("settlements", "escrow"),
        ("reconciliation", "escrow"),
        ("audit/escrow", "escrow"),
    ],
)
def test_protected(gateway, prefix, target):
    path = ROOT + prefix
    method = "POST" if prefix == "auth/logout" else "GET"
    assert gateway.request(path, method, token=False).status_code == 401
    response = gateway.request(
        path,
        method,
        headers={
            "X-User-Id": str(uuid4()),
            "X-User-Roles": "ADMIN",
            "X-Correlation-Id": "t12",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "service": target + "-service",
        "user": gateway.user,
        "role": "SHIPPER",
        "path": path,
    }
    assert response.headers["X-Correlation-Id"] == "t12"


def test_public(gateway):
    for path, method in [
        ("/.well-known/jwks.json", "GET"),
        ("/.well-known/openid-configuration", "GET"),
        (ROOT + "auth/token", "POST"),
        (ROOT + "auth/refresh", "POST"),
    ]:
        response = gateway.request(path, method, token=False, headers={"X-User-Id": "spoof"})
        assert response.status_code == 200
        assert response.json()["service"] == "auth-service"
        assert response.json()["user"] is None
        UUID(response.headers["X-Correlation-Id"])


def test_private_boundary(gateway):
    assert gateway.request("/internal/v1/holds", "POST").status_code == 404
    for path in (
        "/internal",
        "/internal/v1/holds",
        "/verify",
        "/health",
        "/metrics",
        "/gateway/error/404",
        "/degraded/shipments/1",
        ROOT + "loadsX",
    ):
        response = gateway.request(path, token=False)
        assert response.status_code == 404
        UUID(response.headers["X-Correlation-Id"])
    for token in ("bad", gateway.token(audience="freight-internal")):
        response = gateway.request(ROOT + "loads", token=token)
        assert response.status_code == 401
        UUID(response.headers["X-Correlation-Id"])


@pytest.mark.parametrize("path", SENSITIVE)
def test_limit(gateway, path):
    token = gateway.token(user=str(uuid4()))
    for _ in range(10):
        response = gateway.request(ROOT + path, "POST", token=token)
        assert response.status_code == 200, response.text
    response = gateway.request(
        ROOT + path, "POST", token=token, headers={"X-User-Id": str(uuid4())}
    )
    assert response.status_code == 429
    UUID(response.headers["X-Correlation-Id"])
    second = gateway.token(str(uuid4()))
    assert gateway.request(ROOT + path, "POST", token=second).status_code == 200


def test_client_ip_and_reload(gateway):
    path = ROOT + "auth/token"
    active = gateway.dynamic / "rate-limit-active.yml"
    default = active.read_text()
    pid = gateway.traefik.pid
    count = gateway.backends["auth"].calls[path]
    for _ in range(10 - count):
        assert gateway.request(path, "POST", token=False).status_code == 200
    assert gateway.request(path, "POST", token=False).status_code == 429
    with httpx.Client(
        base_url=gateway.client.base_url,
        transport=httpx.HTTPTransport(
            local_address="127.0.0.2",
            verify=ssl.create_default_context(cafile=str(gateway.directory / "cert.pem")),
        ),
    ) as other:
        assert gateway.request(path, "POST", token=False, client=other).status_code == 200

    def switch(text):
        tmp = gateway.directory / "rate-limit.tmp"
        tmp.write_text(text)
        tmp.replace(active)

    try:
        start = time.monotonic()
        switch(default.replace("-default", "-loadtest"))
        response = gateway.request(path, "POST", token=False)
        while response.status_code == 429:
            assert time.monotonic() - start < 10
            time.sleep(0.2)
            response = gateway.request(path, "POST", token=False)
        assert response.status_code == 200
        print(f"Rate-limit reload: {time.monotonic() - start:.3f}s")
        assert gateway.traefik.pid == pid and gateway.traefik.poll() is None
    finally:
        switch(default)


def test_retry(gateway):
    backend = gateway.backends["matching"]
    for method, count in [("GET", 2), ("POST", 1)]:
        path = ROOT + "loads/" + method
        backend.status[path] = 503
        response = gateway.request(path, method)
        assert response.status_code == 503
        UUID(response.headers["X-Correlation-Id"])
        assert backend.calls[path] == count


def test_timeout(gateway):
    start = time.monotonic()
    response = gateway.request(ROOT + "settlements/slow")
    elapsed = time.monotonic() - start
    print(f"Timeout: {elapsed:.3f}s")
    assert response.status_code == 504
    assert 0.75 <= elapsed <= 1.2
    UUID(response.headers["X-Correlation-Id"])


def test_breaker(gateway):
    path = ROOT + "reconciliation/run"
    backend = gateway.backends["escrow"]
    backend.status[path] = 500
    for _ in range(10):
        before = backend.calls[path]
        response = gateway.request(path, "POST")
        if response.status_code == 503:
            assert backend.calls[path] == before
            UUID(response.headers["X-Correlation-Id"])
            break
        assert response.status_code == 500
        time.sleep(0.15)
    else:
        pytest.fail("Circuit breaker never opened")
    del backend.status[path]
    start = time.monotonic()
    while gateway.request(path, "POST").status_code == 503:
        assert time.monotonic() - start < 6
        time.sleep(0.15)
    print(f"Breaker recovery: {time.monotonic() - start:.3f}s")
    assert backend.calls[path] > before


def test_degraded(gateway):
    path = ROOT + "shipments/1"
    for backend in gateway.shipments:
        backend.status[path] = 404
    assert gateway.request(path).status_code == 404
    for backend in gateway.shipments:
        backend.shutdown()
        backend.server_close()
    deadline = time.monotonic() + 10
    while gateway.request(path + "/history").status_code != 404:
        assert time.monotonic() < deadline
        time.sleep(0.2)
    start = time.monotonic()
    response = gateway.request(path)
    elapsed = time.monotonic() - start
    print(f"Offline tracking: {elapsed:.3f}s")
    assert response.status_code == 503, response.text
    assert response.json()["tracking"] == "DELAYED"
    assert elapsed < 1
    UUID(response.headers["X-Correlation-Id"])
    assert gateway.request(path, token=False).status_code == 401
    assert gateway.request(path + "/history").status_code == 404


def test_hung_forward_auth_does_not_bypass_verification(gateway):
    path = ROOT + "users/me"
    backend = gateway.backends["auth"]
    before = backend.calls[path]
    gateway.resume_edge.clear()
    try:
        assert httpx.get(gateway.edge_url + "/ready", trust_env=False).status_code == 200
        with (
            httpx.Client(
                base_url=gateway.client.base_url,
                trust_env=False,
                timeout=1.2,
                verify=ssl.create_default_context(cafile=str(gateway.directory / "cert.pem")),
            ) as client,
            pytest.raises(httpx.ReadTimeout),
        ):
            gateway.request(path, client=client)
        assert backend.calls[path] == before
    finally:
        gateway.resume_edge.set()
    assert gateway.request(path).status_code == 200
