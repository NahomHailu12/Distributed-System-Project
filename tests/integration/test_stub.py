"""Exercise the freight_platform-backed stub listeners on loopback without Docker."""

import json
import runpy
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

COMPOSE = Path(__file__).resolve().parents[2] / "infra/compose"


@pytest.fixture
def stub_mod(monkeypatch):
    monkeypatch.setenv("FREIGHT_LAB_STUBS", "1")
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREIGHT_ENV", "lab")
    monkeypatch.setenv("VERSION", "0.2.0")
    monkeypatch.setenv("CONFIG_VERSION", "test-sha")
    return runpy.run_path(str(COMPOSE / "stub.py"))


@pytest.mark.req("T03")
@pytest.mark.parametrize(("environment", "enabled"), [("development", "1"), ("lab", "0")])
def test_bypass_requires_lab_opt_in(monkeypatch, environment, enabled):
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREIGHT_ENV", environment)
    monkeypatch.setenv("FREIGHT_LAB_STUBS", enabled)
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    rt = mod["_make_runtime"]()
    assert not rt["lab"]
    assert not mod["_build_lab_tags"](8000, rt["lab"])


@pytest.mark.req("LLD-8.6")
def test_registration_contract(stub_mod):
    from freight_platform.consul import build_service_registrations

    rt = stub_mod["_make_runtime"]()
    public, internal = build_service_registrations(
        rt["settings"],
        service_name="stub",
        instance=rt["instance"],
        address=rt["address"],
        public_port=8000,
        internal_port=9000,
        public_tags=stub_mod["_build_lab_tags"](8000, rt["lab"]),
    )
    assert public["ID"] != internal["ID"]
    assert public["Address"] == internal["Address"]
    assert "traefik.enable=true" in public["Tags"]
    assert "freight.lab-stub" in public["Tags"]
    assert not internal["Tags"]
    assert not any("internal" in tag or "middleware" in tag for tag in public["Tags"])
    for service in (public, internal):
        check = service["Check"]
        assert check["HTTP"] == f"http://{service['Address']}:{service['Port']}/ready"
        assert check["Interval"] == "2s"
        assert check["Timeout"] == "500ms"
        assert check["DeregisterCriticalServiceAfter"] == "30s"


@pytest.mark.req("T03")
@pytest.mark.parametrize("role", ["public", "internal", "edge"])
def test_listener_boundaries(stub_mod, role):
    rt = stub_mod["_make_runtime"]()
    rt["edge"] = role == "edge"
    state = stub_mod["SharedShutdownState"](None)
    gate = stub_mod["RequestDrainGate"](state)
    handler = stub_mod["_make_handler"](rt, state, gate, is_internal=(role == "internal"))
    with stub_mod["ThreadingHTTPServer"](("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urlopen(base + "/ready", timeout=2) as response:
                ready = json.load(response)
                assert ready["status"] == "ready"
                assert ready["VERSION"] == "0.2.0"
                assert ready["CONFIG_VERSION"] == "test-sha"
                assert ready["instance"] == rt["instance"]
            if role == "public":
                with urlopen(base + "/metrics", timeout=2) as response:
                    assert b"freight_stub_requests_total 0" in response.read()
                with urlopen(base + "/_lab/api/v1/loads", timeout=2) as response:
                    assert response.status == 200
                for blocked in ("/internal/v1/holds", "/unknown"):
                    with pytest.raises(HTTPError) as error:
                        urlopen(base + blocked, timeout=2)
                    assert error.value.code == 404
                with pytest.raises(HTTPError) as error:
                    urlopen(base + "/api/v1/loads", timeout=2)
                assert error.value.code == 401
                with urlopen(base + "/metrics", timeout=2) as response:
                    body = response.read()
                    assert b"freight_stub_requests_total 1" in body
                    assert b"freight_stub_uptime_seconds" in body
            elif role == "internal":
                with pytest.raises(HTTPError) as error:
                    urlopen(base + "/internal/v1/holds", timeout=2)
                assert error.value.code == 401
                for blocked in ("/api/v1/loads", "/_lab/api/v1/loads", "/metrics"):
                    with pytest.raises(HTTPError) as error:
                        urlopen(base + blocked, timeout=2)
                    assert error.value.code == 404
            else:
                with urlopen(base + "/verify", timeout=2) as response:
                    assert response.status == 200
                    assert response.headers["X-User-Roles"] == "SHIPPER"
                    assert response.headers["X-Correlation-Id"]
                with pytest.raises(HTTPError) as error:
                    urlopen(base + "/metrics", timeout=2)
                assert error.value.code == 404
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.req("T26")
def test_invalid_configuration_fails_fast(monkeypatch):
    monkeypatch.setenv("INFRA_CONSUL_URL", "http://consul:8500")
    monkeypatch.setenv("INFRA_RABBITMQ_HOST", "rabbitmq")
    monkeypatch.setenv("INFRA_REDIS_HOST", "redis")
    monkeypatch.setenv("INFRA_STUB_PORT", "not-a-port")
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    assert mod["main"](["web"]) == 1


@pytest.mark.req("T26")
def test_resolve_address_success(monkeypatch):
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    socket_mod = mod["_resolve_address"].__globals__["socket"]
    monkeypatch.setattr(socket_mod, "gethostbyname", lambda host: "10.0.0.12")
    assert mod["_resolve_address"]("stub-1") == "10.0.0.12"


@pytest.mark.req("T26")
def test_explicit_freight_address_override_and_validation(monkeypatch):
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREIGHT_ADDRESS", "10.20.30.40")
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    assert mod["_make_runtime"]()["address"] == "10.20.30.40"

    for bad in ("", " 10.0.0.1 ", "0.0.0.0", "::", "http://10.0.0.1"):
        monkeypatch.setenv("FREIGHT_ADDRESS", bad)
        with pytest.raises(mod["ConfigurationError"], match="FREIGHT_ADDRESS"):
            mod["_make_runtime"]()


@pytest.mark.req("T26")
def test_resolve_address_retries_then_succeeds(monkeypatch):
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    scope = mod["_resolve_address"].__globals__
    attempts = []

    def flaky(host):
        attempts.append(host)
        if len(attempts) < 3:
            raise OSError("temporary failure in name resolution")
        return "10.0.0.25"

    monkeypatch.setattr(scope["socket"], "gethostbyname", flaky)
    monkeypatch.setattr(scope["time"], "sleep", lambda _: None)
    assert mod["_resolve_address"]("stub-1") == "10.0.0.25"
    assert len(attempts) == 3


@pytest.mark.req("T26")
def test_resolve_address_exhausted_retries_fails_startup(monkeypatch, caplog):
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("FREIGHT_ADDRESS", raising=False)
    mod = runpy.run_path(str(COMPOSE / "stub.py"))
    scope = mod["_resolve_address"].__globals__
    attempts = []

    def always_fail(host):
        attempts.append(host)
        raise OSError("temporary failure in name resolution")

    monkeypatch.setattr(scope["socket"], "gethostbyname", always_fail)
    monkeypatch.setattr(scope["time"], "sleep", lambda _: None)
    with caplog.at_level("ERROR", logger="freight_stub"):
        with pytest.raises(mod["ConfigurationError"], match="Could not resolve container hostname"):
            mod["_resolve_address"]("stub-1")
    assert len(attempts) == 3
    assert "Could not resolve hostname stub-1 after 3 attempts" in caplog.text
    assert mod["main"](["web"]) == 1
