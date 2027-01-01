import json
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from uuid import UUID, uuid4

import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from freight_edge import registration
from freight_edge.app import create_app
from freight_edge.config import Config
from freight_edge.server import EdgeServer
from freight_edge.verification import UserVerifier
from freight_platform.errors import PlatformError
from freight_platform.jwt import JwksCache
from starlette.testclient import TestClient

CONFIG = Config("http://auth-service:8000/.well-known/jwks.json", "http://consul:8500")
USER = str(uuid4())


@pytest.fixture(scope="module")
def private():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk(private, kid="key"):
    return json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key())) | {
        "kid": kid,
        "alg": "RS256",
        "use": "sig",
    }


def issue(private, kid="key", **overrides):
    now = int(time.time())
    claims = {
        "iss": "freight-auth",
        "sub": USER,
        "aud": "freight-api",
        "roles": ["SHIPPER"],
        "iat": now,
        "exp": now + 900,
        "jti": str(uuid4()),
    }
    return jwt.encode(claims | overrides, private, algorithm="RS256", headers={"kid": kid})


def cache(fetch, clock=time.monotonic):
    return JwksCache(CONFIG.jwks_url, fetch=fetch, clock=clock, unavailable_code="AUTH_UNAVAILABLE")


@pytest.fixture
def client(private):
    keys = cache(lambda url: {"keys": [jwk(private)]})
    with TestClient(create_app(CONFIG, keys=keys, registrar=Mock())) as client:
        yield client


def headers(token):
    return {"Authorization": "Bearer " + token}


@pytest.mark.req("T05")
def test_verified_headers_override_spoofing(client, private):
    request = headers(issue(private)) | {
        "X-User-Id": str(uuid4()),
        "X-User-Roles": "ADMIN",
        "X-Correlation-Id": "order-42",
    }
    response = client.get("/verify", headers=request)
    assert response.status_code == 200
    assert response.headers["X-User-Id"] == USER
    assert response.headers["X-User-Roles"] == "SHIPPER"
    assert response.headers["X-Correlation-Id"] == "order-42"
    assert not response.content
    generated = client.get("/verify", headers=headers(issue(private)))
    UUID(generated.headers["X-Correlation-Id"])
    assert 'edge_auth_requests_total{result="success"} 2.0' in client.get("/metrics").text


@pytest.mark.req("T05")
def test_cache_hit_skips_signature_verification(private, monkeypatch):
    fetch = Mock(return_value={"keys": [jwk(private)]})
    keys = cache(fetch)
    verifier = UserVerifier(keys)
    token = issue(private)
    assert verifier.verify(token) == (USER, "SHIPPER")
    decode = Mock(wraps=jwt.decode)
    monkeypatch.setattr(jwt, "decode", decode)
    assert verifier.verify(token) == (USER, "SHIPPER")
    decode.assert_not_called()
    assert verifier.verify(issue(private)) == (USER, "SHIPPER")
    decode.assert_called_once()
    assert fetch.call_count == 1


@pytest.mark.req("T05")
def test_denials(client, private):
    valid = issue(private)
    bad = [
        {},
        {"Authorization": "Basic x"},
        {"Authorization": "Bearer malformed"},
        [("Authorization", "Bearer " + valid)] * 2,
        headers(issue(private, exp=int(time.time()) - 10)),
        headers(issue(private, exp=str(int(time.time()) + 900))),
        headers(issue(private, aud="freight-internal")),
        headers(issue(private, aud=["freight-api", "freight-internal"])),
        headers(issue(private, roles=["SERVICE"])),
        headers(issue(private, sub="not-a-uuid")),
        headers(issue(private, iss="other")),
        headers(issue(private, kid="unknown")),
        headers(valid[:-12] + ("A" if valid[-12] != "A" else "B") + valid[-11:]),
    ]
    for request in bad:
        response = client.get("/verify", headers=request)
        assert response.status_code == 401
        body = response.json()
        assert set(body) == {"status", "error", "message", "timestamp", "correlationId"}
        assert body["error"] == "INVALID_TOKEN"
        assert body["correlationId"] == response.headers["X-Correlation-Id"]
        assert "X-User-Id" not in response.headers and "X-User-Roles" not in response.headers
    assert valid not in client.get("/metrics").text


@pytest.mark.req("NFR-06")
def test_degraded_tracking_and_private_routes(client):
    start = time.monotonic()
    response = client.get("/degraded/shipments/abc", headers={"X-Correlation-Id": "abc"})
    assert time.monotonic() - start < 1
    assert response.status_code == 503
    assert response.json()["tracking"] == response.json()["error"] == "DELAYED"
    assert response.json()["correlationId"] == response.headers["X-Correlation-Id"] == "abc"
    assert client.get("/health").status_code == client.get("/ready").status_code == 200
    assert client.get("/api/v1/users/me").status_code == 404
    assert client.get("/.well-known/jwks.json").status_code == 404
    assert "jwks_age_seconds" in client.get("/metrics").text
    server = EdgeServer(client.app)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert client.get("/ready").status_code == 503
    assert client.get("/health").status_code == 200


@pytest.mark.req("T05")
def test_cold_and_warm_outage(private):
    now = [0]
    fetch = Mock(side_effect=[OSError(), {"keys": [jwk(private)]}, OSError()])
    keys = cache(fetch, clock=lambda: now[0])
    with TestClient(create_app(CONFIG, keys=keys, registrar=Mock())) as client:
        token = headers(issue(private))
        response = client.get("/verify", headers=token)
        assert response.status_code == 503 and response.json()["error"] == "AUTH_UNAVAILABLE"
        assert client.get("/ready").status_code == 200
        now[0] = 31
        assert client.get("/verify", headers=token).status_code == 200
        now[0] = 62
        assert not keys.initialize(attempts=1)
        assert client.get("/verify", headers=token).status_code == 200
        assert fetch.call_count == 3


@pytest.mark.req("T05")
def test_rotation_and_bounded_refresh(private):
    now = [0]
    old = jwk(private)
    new = jwk(private, "new")
    fetch = Mock(side_effect=[{"keys": [old]}, {"keys": [old, new]}, {"keys": [new]}])
    keys = cache(fetch, clock=lambda: now[0])
    assert keys.initialize(attempts=1)
    verifier = UserVerifier(keys)
    original = issue(private)
    assert verifier.verify(original) == (USER, "SHIPPER")
    now[0] = 31
    rotated = issue(private, "new")
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(verifier.verify, [rotated] * 20)) == [(USER, "SHIPPER")] * 20
    assert fetch.call_count == 2
    assert verifier.verify(original) == (USER, "SHIPPER")
    now[0] = 62
    assert keys.initialize(attempts=1)
    with pytest.raises(PlatformError, match="Invalid access token"):
        verifier.verify(original)
    assert len(verifier.entries) == 1
    assert verifier.verify(rotated) == (USER, "SHIPPER")


@pytest.mark.req("T05")
def test_token_cache_bound_and_expiry(private, monkeypatch):
    keys = cache(lambda url: {"keys": [jwk(private)]})
    now = [int(time.time())]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now[0], tz)

    monkeypatch.setattr(jwt.api_jwt, "datetime", Clock)
    verifier = UserVerifier(keys, capacity=2, clock=lambda: now[0])
    tokens = [issue(private, exp=now[0] + 900) for _ in range(3)]
    for token in tokens:
        verifier.verify(token)
    assert len(verifier.entries) == 2
    assert all(isinstance(digest, bytes) and len(digest) == 32 for digest in verifier.entries)
    now[0] += 904
    assert verifier.verify(tokens[-1]) == (USER, "SHIPPER")
    assert len(verifier.entries) == 1
    now[0] += 1
    with pytest.raises(PlatformError) as error:
        verifier.verify(tokens[-1])
    assert error.value.status_code == 401
    assert len(verifier.entries) == 1


@pytest.mark.req("T05")
def test_registration_and_dns(monkeypatch):
    address = Mock(side_effect=[socket.gaierror(), "172.17.0.3"])
    monkeypatch.setattr(registration.socket, "gethostbyname", address)
    monkeypatch.setattr(registration.socket, "gethostname", lambda: "replica")
    monkeypatch.setattr(registration.time, "sleep", Mock())
    registrar = registration.make_registrar(CONFIG)
    record = registrar._services[0]
    assert record["ID"] == "edge-auth-replica" and record["Tags"] == []
    assert record["Check"]["HTTP"] == "http://172.17.0.3:8000/ready"
    assert record["Check"]["Timeout"] == "500ms" and address.call_count == 2


@pytest.mark.req("T05")
@pytest.mark.parametrize(
    "url",
    [
        "http://edge-auth:8000/.well-known/jwks.json",
        "https://auth-service/wrong",
        "file:///tmp/jwks",
    ],
)
def test_untrusted_source(monkeypatch, url):
    monkeypatch.setenv("FREIGHT_JWKS_URL", url)
    monkeypatch.setenv("INFRA_CONSUL_URL", CONFIG.consul_url)
    with pytest.raises(ValueError):
        Config.load()


@pytest.mark.req("T05")
def test_loopback_http_jwks_and_outage(private):
    """Exercise the real ASGI server and HTTP key fetch without an issuer container."""
    import httpx

    class Issuer(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/.well-known/jwks.json"
            body = json.dumps({"keys": [jwk(private)]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Issuer) as issuer, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        config = Config(
            f"http://127.0.0.1:{issuer.server_port}/.well-known/jwks.json", CONFIG.consul_url
        )
        registrar = Mock()
        app = create_app(config, registrar=registrar)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        issuer_thread = threading.Thread(target=issuer.serve_forever)
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        issuer_thread.start()
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            with httpx.Client(base_url=url, trust_env=False, timeout=5) as client:
                assert client.get("/verify").status_code == 401
                assert client.get("/verify", headers=headers(issue(private))).status_code == 200
                issuer.shutdown()
                issuer.server_close()
                # A different token also needs cryptographic verification with the cached key.
                assert client.get("/verify", headers=headers(issue(private))).status_code == 200
        finally:
            server.should_exit = True
            issuer.shutdown()
            issuer_thread.join(timeout=5)
            worker.join(timeout=10)
        assert not worker.is_alive()
        registrar.stop.assert_called_once()
