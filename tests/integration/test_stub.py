"""Exercise the temporary listeners on loopback without requiring a Docker daemon."""

import json
import runpy
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

COMPOSE = Path(__file__).resolve().parents[2] / "infra/compose"


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setenv("FREIGHT_LAB_STUBS", "1")
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREIGHT_ENV", "lab")
    return runpy.run_path(str(COMPOSE / "stub.py"))


@pytest.mark.req("T03")
@pytest.mark.parametrize(("environment", "enabled"), [("development", "1"), ("lab", "0")])
def test_bypass_requires_lab_opt_in(monkeypatch, environment, enabled):
    for line in (COMPOSE.parent / "config/base.env").read_text().splitlines():
        key, value = line.split("=", 1)
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FREIGHT_ENV", environment)
    monkeypatch.setenv("FREIGHT_LAB_STUBS", enabled)
    module = runpy.run_path(str(COMPOSE / "stub.py"))
    assert not module["LAB"]
    assert not module["registration"]("stub", 8000)["Tags"]


@pytest.mark.req("LLD-8.6")
def test_registration_contract(stub):
    public = stub["registration"]("stub", 8000)
    internal = stub["registration"]("stub-internal", 9000)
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
def test_listener_boundaries(stub, role):
    with stub["ThreadingHTTPServer"](("127.0.0.1", 0), stub["Handler"]) as server:
        settings = stub["Handler"].do_GET.__globals__
        settings["EDGE"] = role == "edge"
        settings["PUBLIC" if role != "internal" else "INTERNAL"] = server.server_port
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urlopen(base + "/ready", timeout=2) as response:
                assert json.load(response)["instance"] == stub["INSTANCE"]
            if role == "public":
                with urlopen(base + "/metrics", timeout=2) as response:
                    assert b"freight_stub_requests_total 0" in response.read()
            for path, allowed in [
                ("/_lab/api/v1/loads", "public"),
                ("/api/v1/loads", "never"),
                ("/internal/v1/holds", "internal"),
                ("/verify", "edge"),
            ]:
                if role == allowed:
                    with urlopen(base + path, timeout=2) as response:
                        assert response.status == 200
                        if role == "edge":
                            assert response.headers["X-User-Roles"] == "SHIPPER"
                            assert response.headers["X-Correlation-Id"]
                else:
                    with pytest.raises(HTTPError) as error:
                        urlopen(base + path, timeout=2)
                    assert error.value.code == 404
            if role == "public":
                with urlopen(base + "/metrics", timeout=2) as response:
                    body = response.read()
                    assert b"freight_stub_requests_total 1" in body
                    assert b"freight_stub_uptime_seconds" in body
            else:
                with pytest.raises(HTTPError) as error:
                    urlopen(base + "/metrics", timeout=2)
                assert error.value.code == 404
        finally:
            server.shutdown()
            thread.join()
