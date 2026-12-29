"""Live T26 Compose lifecycle checks and 3-replica /ready version verification."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infra/compose/docker-compose.yml"
PROJECT = os.getenv("FREIGHT_TEST_PROJECT", "")
LIVE = pytest.mark.skipif(
    PROJECT != "freight-t03" and not PROJECT.startswith("freight-t03-smoke-"),
    reason="Requires an isolated freight-t03 Compose project",
)

_READY_SNIPPET = (
    "import urllib.request; "
    "print(urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3).read().decode())"
)
_CONSUL_COUNTS_SNIPPET = """
import json
from urllib.request import urlopen
pub = json.load(urlopen("http://consul:8500/v1/health/service/stub?passing=true", timeout=3))
intl = json.load(
    urlopen("http://consul:8500/v1/health/service/stub-internal?passing=true", timeout=3)
)
print(json.dumps({"public": len(pub), "internal": len(intl)}))
"""


def _compose(
    *args: str, check: bool = True, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            PROJECT or "freight-t03",
            "-f",
            str(COMPOSE),
            "--profile",
            "core",
            *args,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def _stub_containers() -> list[str]:
    out = _compose("ps", "-q", "stub").stdout.strip()
    return [line.strip() for line in out.splitlines() if line.strip()]


def _docker_exec_json(container: str, code: str) -> dict:
    out = subprocess.check_output(
        ["docker", "exec", container, "python", "-c", code],
        text=True,
        timeout=30,
    )
    return json.loads(out)


def _http_status_in_container(container: str, url: str, timeout: int = 5) -> int:
    code = (
        "import urllib.request, urllib.error\n"
        f"try:\n    urllib.request.urlopen({url!r}, timeout={timeout})\n    print(200)\n"
        "except urllib.error.HTTPError as e:\n    print(e.code)\n"
    )
    return int(
        subprocess.check_output(
            ["docker", "exec", container, "python", "-c", code],
            text=True,
            timeout=30,
        ).strip()
    )


@LIVE
@pytest.mark.req("T26-1")
def test_invalid_config_exits_with_readable_error():
    """Check 1: Invalid setting stops container startup with a readable ConfigurationError."""
    result = _compose(
        "run",
        "--rm",
        "--no-deps",
        "-e",
        "INFRA_STUB_PORT=not-a-port",
        "stub",
        check=False,
        timeout=60,
    )
    assert result.returncode != 0
    combined = result.stdout + result.stderr
    assert "INFRA_STUB_PORT" in combined
    assert "Invalid configuration" in combined


@LIVE
@pytest.mark.req("T26-2")
def test_consul_outage_recovery():
    """Check 2: Web service stays up while Consul is down and re-registers on recovery."""
    before = json.loads(
        _compose("exec", "-T", "stub", "python", "-c", _CONSUL_COUNTS_SNIPPET).stdout
    )
    assert before["public"] == 3
    assert before["internal"] == 3

    _compose("stop", "consul")
    try:
        containers = _stub_containers()
        assert len(containers) == 3
        ready = _docker_exec_json(containers[0], _READY_SNIPPET)
        assert ready["status"] == "ready"
    finally:
        _compose("start", "consul")

    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            check = _compose(
                "exec",
                "-T",
                "stub",
                "python",
                "-c",
                _CONSUL_COUNTS_SNIPPET,
                check=False,
            )
            if check.returncode == 0:
                counts = json.loads(check.stdout)
                if counts["public"] == 3 and counts["internal"] == 3:
                    return
        except Exception:
            pass
        time.sleep(1)
    pytest.fail("Consul did not recover all 3 public and 3 internal registrations within 45s")


@LIVE
@pytest.mark.req("T26-2")
def test_cold_start_without_consul_registers_on_recovery():
    """Check 2b: Fresh stub serves /ready=200 without Consul and registers on recovery."""
    config = json.loads(_compose("config", "--format", "json").stdout)
    assert "consul" not in config["services"]["stub"].get("depends_on", {})

    suffix = uuid.uuid4().hex[:8]
    instance = f"cold-consul-{suffix}"
    container_name = f"{PROJECT or 'freight-t03'}-{instance}"
    expected_pub_id = f"stub-{instance}"
    expected_int_id = f"stub-internal-{instance}"
    consul_ids_snippet = """
import json
from urllib.request import urlopen
def ids(name):
    url = f"http://consul:8500/v1/health/service/{name}?passing=true"
    return [item["Service"]["ID"] for item in json.load(urlopen(url, timeout=3))]
print(json.dumps({"public": ids("stub"), "internal": ids("stub-internal")}))
"""
    existing_stubs = _stub_containers()
    assert len(existing_stubs) == 3

    created_container = False
    consul_stopped = False
    try:
        _compose("stop", "consul")
        consul_stopped = True

        run_result = _compose(
            "run",
            "-d",
            "--no-deps",
            "--name",
            container_name,
            "-e",
            f"FREIGHT_INSTANCE={instance}",
            "stub",
            timeout=60,
        )
        created_container = True
        fresh_id = run_result.stdout.strip() or container_name

        ready_deadline = time.monotonic() + 30
        ready_ok = False
        while time.monotonic() < ready_deadline:
            try:
                if _http_status_in_container(fresh_id, "http://127.0.0.1:8000/ready", 3) == 200:
                    ready_ok = True
                    break
            except subprocess.CalledProcessError:
                pass
            time.sleep(0.5)
        assert ready_ok, f"Fresh stub {instance} did not return HTTP 200 on /ready without Consul"

        ready_body = _docker_exec_json(fresh_id, _READY_SNIPPET)
        assert ready_body["status"] == "ready"
        assert ready_body["instance"] == instance

        _compose("start", "consul")
        consul_stopped = False

        reg_deadline = time.monotonic() + 45
        registered = False
        while time.monotonic() < reg_deadline:
            try:
                check = _compose(
                    "exec",
                    "-T",
                    "stub",
                    "python",
                    "-c",
                    consul_ids_snippet,
                    check=False,
                )
                if check.returncode == 0:
                    ids = json.loads(check.stdout)
                    if expected_pub_id in ids["public"] and expected_int_id in ids["internal"]:
                        registered = True
                        break
            except Exception:
                pass
            time.sleep(0.5)
        assert registered, (
            f"Fresh stub {instance} did not register both {expected_pub_id} and "
            f"{expected_int_id} after Consul recovery within 45s"
        )
    finally:
        if created_container:
            subprocess.run(
                ["docker", "stop", "-t", "15", container_name],
                check=False,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                check=False,
                capture_output=True,
                timeout=30,
            )
        if consul_stopped:
            _compose("start", "consul", check=False)

    health_deadline = time.monotonic() + 45
    while time.monotonic() < health_deadline:
        statuses = [
            subprocess.check_output(
                ["docker", "inspect", "--format", "{{.State.Health.Status}}", cid],
                text=True,
                timeout=10,
            ).strip()
            for cid in existing_stubs
        ]
        consul_check = _compose(
            "exec",
            "-T",
            "stub",
            "python",
            "-c",
            _CONSUL_COUNTS_SNIPPET,
            check=False,
        )
        if all(status == "healthy" for status in statuses) and consul_check.returncode == 0:
            counts = json.loads(consul_check.stdout)
            if counts["public"] == 3 and counts["internal"] == 3:
                return
        time.sleep(0.5)
    pytest.fail("Existing 3 stub replicas did not remain healthy and registered within 45s")


@LIVE
@pytest.mark.req("T26-3")
def test_graceful_sigterm_drains_and_deregisters():
    """Check 3: Slow in-flight request completes on SIGTERM and both Consul entries disappear."""
    containers = _stub_containers()
    assert len(containers) == 3
    target = containers[0]
    instance = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.Config.Hostname}}", target],
        text=True,
    ).strip()

    slow_snippet = (
        "import urllib.request; "
        "url = 'http://127.0.0.1:8000/_lab/api/v1/loads?_sleep=2'; "
        "print(urllib.request.urlopen(url, timeout=15).read().decode())"
    )
    services_snippet = (
        "import json; from urllib.request import urlopen; "
        "data = json.load(urlopen('http://consul:8500/v1/agent/services', timeout=3)); "
        "print(json.dumps(list(data.keys())))"
    )
    result_box: dict[str, object] = {}

    def slow_request() -> None:
        try:
            out = subprocess.check_output(
                ["docker", "exec", target, "python", "-c", slow_snippet],
                text=True,
                timeout=20,
            )
            result_box["body"] = json.loads(out)
        except Exception as exc:
            result_box["error"] = exc

    thread = threading.Thread(target=slow_request)
    thread.start()
    entered_deadline = time.monotonic() + 10
    while time.monotonic() < entered_deadline:
        logs = subprocess.check_output(
            ["docker", "logs", "--tail", "50", target],
            text=True,
            stderr=subprocess.STDOUT,
            timeout=10,
        )
        if f"slow_request_entered instance={instance}" in logs:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"Slow request did not enter handler on {instance} within 10s")

    try:
        subprocess.run(["docker", "kill", "--signal=SIGTERM", target], check=True, timeout=10)
        thread.join(timeout=20)
        assert "error" not in result_box, result_box.get("error")
        assert result_box["body"]["instance"] == instance

        survivor = containers[1]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            data = _docker_exec_json(survivor, services_snippet)
            if f"stub-{instance}" not in data and f"stub-internal-{instance}" not in data:
                return
            time.sleep(0.5)
        pytest.fail(f"Consul registrations for {instance} did not deregister after SIGTERM")
    finally:
        exit_deadline = time.monotonic() + 20
        while time.monotonic() < exit_deadline:
            running = subprocess.check_output(
                ["docker", "inspect", "--format", "{{.State.Running}}", target],
                text=True,
            ).strip()
            if running == "false":
                break
            time.sleep(0.5)
        subprocess.run(["docker", "start", target], check=True, timeout=30, capture_output=True)
        deadline = time.monotonic() + 30
        recovered = False
        while time.monotonic() < deadline:
            status = subprocess.check_output(
                ["docker", "inspect", "--format", "{{.State.Health.Status}}", target],
                text=True,
            ).strip()
            if status == "healthy":
                recovered = True
                break
            time.sleep(0.5)
        assert recovered, f"Restarted stub container {instance} did not become healthy within 30s"


@LIVE
@pytest.mark.req("T26-4")
def test_database_readiness_and_versions():
    """Check 4: /ready returns VERSION, CONFIG_VERSION, instance and 503 when local DB is down."""
    containers = _stub_containers()
    assert len(containers) == 3
    target = containers[0]

    body = _docker_exec_json(target, _READY_SNIPPET)
    assert body["status"] == "ready"
    assert body["VERSION"]
    assert body["CONFIG_VERSION"]
    assert body["instance"]

    _compose("stop", "matching-db")
    try:
        assert _http_status_in_container(target, "http://127.0.0.1:8000/ready") == 503
    finally:
        _compose("start", "matching-db")
        deadline = time.monotonic() + 45
        db_ready = False
        while time.monotonic() < deadline:
            status = _compose(
                "exec",
                "-T",
                "matching-db",
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "postgres",
                "-d",
                "matching_db",
                check=False,
            )
            if status.returncode == 0:
                db_ready = True
                break
            time.sleep(1)
        assert db_ready, "matching-db did not become ready within 45s"

        ready_deadline = time.monotonic() + 30
        stub_ready = False
        while time.monotonic() < ready_deadline:
            if _http_status_in_container(target, "http://127.0.0.1:8000/ready") == 200:
                stub_ready = True
                break
            time.sleep(0.5)
        assert stub_ready, "stub /ready did not recover to HTTP 200 within 30s"


@LIVE
@pytest.mark.req("T26-5")
def test_public_listener_rejects_internal_routes():
    """Check 5: Public listener (8000) returns 404 for /internal/ routes."""
    target = _stub_containers()[0]
    assert _http_status_in_container(target, "http://127.0.0.1:8000/internal/v1/holds", 3) == 404


@LIVE
@pytest.mark.req("T26-6")
def test_real_rs256_jwt_audience_enforcement_on_both_listeners():
    """Check 6: Wrong-audience real signed RS256 JWTs return 401 on both listeners."""
    jwt = pytest.importorskip("jwt")
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key())) | {
        "kid": "live-k1",
        "alg": "RS256",
        "use": "sig",
    }

    def sign(sub: str, aud: str, role: str) -> str:
        now = int(time.time())
        return jwt.encode(
            {
                "iss": "freight-auth",
                "aud": aud,
                "sub": sub,
                "roles": [role],
                "iat": now,
                "exp": now + 300,
                "jti": f"{sub}-{aud}-{role}",
            },
            private_key,
            algorithm="RS256",
            headers={"kid": "live-k1"},
        )

    tokens = {
        "pub_valid": sign("u1", "freight-api", "SHIPPER"),
        "pub_wrong_aud": sign("svc", "freight-internal", "SERVICE"),
        "int_valid": sign("svc", "freight-internal", "SERVICE"),
        "int_wrong_aud": sign("u1", "freight-api", "SHIPPER"),
        "pub_svc_role": sign("svc", "freight-api", "SERVICE"),
        "int_user_role": sign("u1", "freight-internal", "SHIPPER"),
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        jwks_path = Path(tmpdir) / "jwks.json"
        jwks_path.write_text(json.dumps({"keys": [jwk]}), encoding="utf-8")
        tokens_path = Path(tmpdir) / "tokens.json"
        tokens_path.write_text(json.dumps(tokens), encoding="utf-8")

        script = """
import json, os, runpy, threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

os.environ.update({
    "INFRA_CONSUL_URL": "http://consul:8500",
    "INFRA_RABBITMQ_HOST": "rabbitmq",
    "INFRA_REDIS_HOST": "redis",
    "INFRA_STUB_PORT": "18001",
    "INFRA_STUB_INTERNAL_PORT": "19001",
    "FREIGHT_ENV": "production",
    "FREIGHT_LAB_STUBS": "0",
    "FREIGHT_JWKS_FILE": "/tmp/test-jwks.json",
})
tokens = json.loads(open("/tmp/test-tokens.json", encoding="utf-8").read())
mod = runpy.run_path("/app/stub.py")
rt = mod["_make_runtime"]()
state = mod["SharedShutdownState"](None)
gate = mod["RequestDrainGate"](state)
pub_h = mod["_make_handler"](rt, state, gate, is_internal=False)
int_h = mod["_make_handler"](rt, state, gate, is_internal=True)
pub = mod["ThreadingHTTPServer"](("127.0.0.1", 18001), pub_h)
intl = mod["ThreadingHTTPServer"](("127.0.0.1", 19001), int_h)
for srv in (pub, intl):
    threading.Thread(target=srv.serve_forever, daemon=True).start()

def call(url, token):
    req = Request(url, headers={"Authorization": "Bearer " + token})
    try:
        with urlopen(req, timeout=3) as resp:
            return resp.status
    except HTTPError as exc:
        return exc.code

try:
    print(json.dumps({
        "pub_valid": call("http://127.0.0.1:18001/api/v1/loads", tokens["pub_valid"]),
        "pub_wrong_aud": call("http://127.0.0.1:18001/api/v1/loads", tokens["pub_wrong_aud"]),
        "int_valid": call("http://127.0.0.1:19001/internal/v1/holds", tokens["int_valid"]),
        "int_wrong_aud": call("http://127.0.0.1:19001/internal/v1/holds", tokens["int_wrong_aud"]),
        "pub_svc_role": call("http://127.0.0.1:18001/api/v1/loads", tokens["pub_svc_role"]),
        "int_user_role": call("http://127.0.0.1:19001/internal/v1/holds", tokens["int_user_role"]),
    }))
finally:
    for srv in (pub, intl):
        srv.shutdown()
        srv.server_close()
"""
        proc = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{jwks_path}:/tmp/test-jwks.json:ro",
                "-v",
                f"{tokens_path}:/tmp/test-tokens.json:ro",
                f"freight-stub:{os.getenv('FREIGHT_VERSION', '0.2.0')}",
                "python",
                "-c",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        results = json.loads(proc.stdout)
        assert results == {
            "pub_valid": 200,
            "pub_wrong_aud": 401,
            "int_valid": 200,
            "int_wrong_aud": 401,
            "pub_svc_role": 403,
            "int_user_role": 403,
        }


@LIVE
@pytest.mark.req("T26-REPLICAS")
def test_three_replicas_report_matching_versions():
    """Query each of the 3 stub replicas' /ready directly and record evidence."""
    containers = _stub_containers()
    assert len(containers) == 3

    records = []
    for container in containers:
        body = _docker_exec_json(container, _READY_SNIPPET)
        assert body["status"] == "ready"
        records.append(body)

    assert len({r["instance"] for r in records}) == 3
    assert len({r["VERSION"] for r in records}) == 1
    assert len({r["CONFIG_VERSION"] for r in records}) == 1

    evidence_dir = ROOT / "results" / PROJECT
    evidence_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"instance={r['instance']} VERSION={r['VERSION']} "
        f"CONFIG_VERSION={r['CONFIG_VERSION']} status={r['status']}"
        for r in records
    ]
    (evidence_dir / "replicas-ready.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
