"""Run the isolated T04 lab through Traefik. Emit only non-secret evidence."""

import json
import os
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import jwt
from auth_demo import CERT, ROOT, demo, grant, verifiers
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from freight_platform.errors import PlatformError

TOKEN = "/api/v1/auth/token"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
PROFILE = "/api/v1/users/me"
JWKS = "/.well-known/jwks.json"
DISCOVERY = "/.well-known/openid-configuration"
ORIGIN = "https://localhost:28443"
PROJECT = "freight-t04-" + uuid4().hex[:8]
COMPOSE = [
    "docker",
    "compose",
    "-p",
    PROJECT,
    "--profile",
    "core",
    "-f",
    "infra/compose/docker-compose.yml",
    "-f",
    "infra/compose/auth-migrate.yml",
    "-f",
    "infra/compose/auth.yml",
]


def run(*args, stdin=None, check=True):
    result = subprocess.run(args, input=stdin, capture_output=True, timeout=180, check=check)
    return result.stdout.decode().strip()


def compose(*args, **options):
    return run(*COMPOSE, *args, **options)


def sql(statement):
    return compose(
        "exec",
        "-T",
        "auth-db",
        "psql",
        "-X",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "auth_db",
        "-Atc",
        statement,
    )


def request(path, body=None, token=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(headers or {})
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    req = Request(ORIGIN + path, data=data, headers=headers)
    try:
        with urlopen(req, timeout=10, context=ssl.create_default_context(cafile=str(CERT))) as res:
            payload = res.read()
            return res.status, json.loads(payload) if payload else None, res.headers
    except HTTPError as error:
        return error.code, None, error.headers


def health():
    code = """import json,urllib.request
url = 'http://consul:8500/v1/health/service/auth-service?passing=true'
data = json.load(urllib.request.urlopen(url, timeout=2))
print(json.dumps(sorted((e['Service']['ID'],e['Service']['Address'],e['Service']['Port'],
    [c['Status'] for c in e['Checks']]) for e in data)))"""
    return json.loads(compose("exec", "-T", "auth-service", "python", "-c", code))


def wait_ready(expected=None):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            records = health()
            if (
                len(records) == 2
                and (not expected or records == expected)
                and request(JWKS)[0] == 200
            ):
                return records
        except (OSError, subprocess.CalledProcessError):
            pass
        time.sleep(1)
    raise RuntimeError("Consul or gateway readiness timeout")


def seed():
    assert "No migrations to apply" in compose("run", "--rm", "--no-deps", "auth-schema")
    assert sql("SELECT count(*) FROM users") == "0"
    compose("run", "--rm", "--no-deps", "auth-seed")
    hashes = (
        "SELECT md5(string_agg(digest, ',' ORDER BY digest)) FROM "
        "(SELECT password_hash AS digest FROM users UNION ALL "
        "SELECT secret_hash FROM service_clients) credentials"
    )
    first = sql(hashes)
    compose("run", "--rm", "--no-deps", "auth-seed")
    assert sql(hashes) == first
    assert sql("SELECT count(*) FROM users") == "6"
    assert sql("SELECT count(*) FROM service_clients") == "3"
    assert sql("SELECT pg_has_role('freight_monitor','pg_monitor','member')") == "t"
    assert sql("SELECT has_table_privilege('freight_auth','audit_log','UPDATE')") == "f"
    assert sql("SELECT has_table_privilege('freight_auth','signing_keys','SELECT')") == "t"
    for permission in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
        assert (
            sql(f"SELECT has_table_privilege('freight_auth','signing_keys','{permission}')") == "f"
        )
    assert sql("SELECT count(*) FROM signing_keys WHERE public_pem LIKE '%PRIVATE%'") == "0"
    print(
        "Migration replay, monitoring role, 6 users, 3 clients, unchanged hashes "
        "and public PEM: PASS"
    )


def start_without_consul():
    compose("up", "-d", "--wait", "--wait-timeout", "120", "auth-service")
    assert not compose("ps", "-q", "consul")
    assert len(compose("ps", "-q", "auth-service").splitlines()) == 2
    print("Both issuers ready before Consul startup: PASS")
    compose("up", "-d", "--wait", "--wait-timeout", "120", "traefik")
    return wait_ready()


def verify_shutdown(records, token):
    """Hold a profile lookup in PostgreSQL while the replica receives SIGTERM."""
    target = records[0][0].removeprefix("auth-service-")
    containers = json.loads(
        run("docker", "inspect", *compose("ps", "-q", "auth-service").splitlines())
    )
    victim = next(item for item in containers if item["Config"]["Hostname"] == target)
    survivor = next(item for item in containers if item["Id"] != victim["Id"])
    address = records[0][1]
    probe = """import sys, urllib.request, urllib.error
request = urllib.request.Request('http://' + sys.argv[1] + ':8000' + sys.argv[2],
                                 headers={'Host': 'localhost'})
token = sys.stdin.read()
if token:
    request.add_header('Authorization', 'Bearer ' + token)
try:
    with urllib.request.urlopen(request, timeout=20) as response:
        print(response.status)
except urllib.error.HTTPError as error:
    print(error.code)
"""

    def probe_replica(path, bearer=""):
        return run(
            "docker",
            "exec",
            "-i",
            survivor["Id"],
            "python",
            "-c",
            probe,
            address,
            path,
            stdin=bearer.encode(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        lock = subprocess.Popen(
            [
                *COMPOSE,
                "exec",
                "-T",
                "auth-db",
                "psql",
                "-X",
                "-qAt",
                "-U",
                "postgres",
                "-d",
                "auth_db",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        try:
            lock.stdin.write(b"BEGIN; LOCK TABLE users IN ACCESS EXCLUSIVE MODE; SELECT 1;\n")
            lock.stdin.flush()
            assert lock.stdout.readline().strip() == b"1"
            profile = pool.submit(probe_replica, PROFILE, token)
            deadline = time.monotonic() + 10
            while (
                sql(
                    "SELECT count(*) FROM pg_stat_activity WHERE usename='freight_auth' "
                    "AND wait_event_type='Lock'"
                )
                == "0"
            ):
                assert time.monotonic() < deadline, "Profile request did not reach the database"
                time.sleep(0.1)
            stopping = pool.submit(run, "docker", "stop", "--time", "50", victim["Id"])
            deadline = time.monotonic() + 5
            while probe_replica("/ready") != "503":
                assert time.monotonic() < deadline, "Readiness did not change during shutdown"
                time.sleep(0.1)
            assert not profile.done()
            registry = run(
                "docker",
                "exec",
                survivor["Id"],
                "python",
                "-c",
                "import urllib.request; print(urllib.request.urlopen("
                "'http://consul:8500/v1/agent/services', timeout=2).read().decode())",
            )
            assert records[0][0] not in json.loads(registry)
        finally:
            lock.communicate(b"ROLLBACK;\n", timeout=10)
        assert profile.result(timeout=15) == "200"
        stopping.result(timeout=50)
    print("Shutdown: readiness 503, Consul deregistration and in-flight profile 200: PASS")


def verify_routes():
    status, discovery, _ = request(DISCOVERY, headers={"X-Forwarded-Host": "spoof.invalid"})
    assert status == 200 and discovery["issuer"] == "freight-auth"
    for name, path in [
        ("token_endpoint", TOKEN),
        ("refresh_endpoint", REFRESH),
        ("jwks_uri", JWKS),
    ]:
        assert discovery[name] == ORIGIN + path
    status, keys, headers = request(JWKS)
    assert status == 200 and headers["Cache-Control"] == "public, max-age=30"
    assert len(keys["keys"]) == 1
    assert set(keys["keys"][0]) == {"kid", "alg", "use", "kty", "n", "e"}
    for path in ("/internal/", "/health", "/ready", "/_lab/api/v1/loads", TOKEN, LOGOUT):
        assert request(path)[0] == 404
    assert request(PROFILE, {}, headers={"X-User-Roles": "ADMIN"})[0] == 404
    assert request(PROFILE, headers={"X-User-Roles": "ADMIN"})[0] == 401
    print("Discovery, trusted HTTPS origin, JWKS cache and gateway isolation: PASS")


def check_limit():
    # Keep the burst independent of the time spent hashing the nine real logins.
    # Each replica has a distinct source IP on the private Compose network.
    code = """import http.client, json, socket, ssl, sys, time
cert, body, count = json.load(sys.stdin)
ctx = ssl.create_default_context(cadata=cert)
start = time.monotonic()
statuses = []
for i in range(count):
    conn = http.client.HTTPSConnection('localhost', context=ctx, timeout=5)
    conn.sock = ctx.wrap_socket(socket.create_connection(('traefik',443), timeout=5),
                                server_hostname='localhost')
    conn.request('POST', '/api/v1/auth/token', json.dumps(body),
                 {'Content-Type':'application/json', 'X-Forwarded-For':f'192.0.2.{i+1}'})
    response = conn.getresponse()
    statuses.append(response.status)
    response.read()
    conn.close()
print(json.dumps([statuses, time.monotonic() - start]))"""

    def probe(index, body, count):
        data = json.dumps([CERT.read_text(), body, count]).encode()
        try:
            result = compose(
                "exec", "-T", "--index", index, "auth-service", "python", "-c", code, stdin=data
            )
        except subprocess.CalledProcessError as error:
            reason = error.stderr.decode().splitlines()[-1].split(":")[0]
            raise RuntimeError(f"IP probe failed on replica {index}: {reason}") from None
        return json.loads(result)

    statuses, elapsed = probe("1", {}, 12)
    assert statuses == [400] * 10 + [429, 429], statuses
    assert elapsed < 6
    assert probe("2", grant("matching-service", True), 1)[0] == [200]
    print(
        f"A1 burst {elapsed:.2f}s. Requests 11 and 12: 429 despite spoofed headers. "
        "Separate IP: 200."
    )


def verify_grants():
    verifiers_by_audience = verifiers(ORIGIN)
    users = verifiers_by_audience["freight-api"]
    services = verifiers_by_audience["freight-internal"]
    tokens = {}
    for name, role in [
        ("shipper", "SHIPPER"),
        ("truck_owner", "TRUCK_OWNER"),
        ("broker", "BROKER"),
        ("customs", "CUSTOMS_AGENT"),
        ("finance", "FINANCE_OFFICER"),
        ("admin", "ADMIN"),
    ]:
        response = demo(ORIGIN, name, False, users)
        claims = users.verify(response["accessToken"])
        assert claims["roles"] == [role] and claims["exp"] - claims["iat"] == 900
        status, profile, _ = request(
            PROFILE, token=response["accessToken"], headers={"X-User-Roles": "ADMIN"}
        )
        assert status == 200 and profile["role"] == role and profile["id"] == claims["sub"]
        tokens[name] = response
    for name in ("matching-service", "escrow-service", "shipment-event-service"):
        response = demo(ORIGIN, name, True, services)
        assert set(response) == {"accessToken", "expiresIn"}
        claims = services.verify(response["accessToken"])
        assert claims["roles"] == ["SERVICE"] and claims["sub"] == name
        assert claims["exp"] - claims["iat"] == 300
        assert request(PROFILE, token=response["accessToken"])[0] == 401
        assert request(LOGOUT, {}, token=response["accessToken"])[0] == 401
        tokens[name] = response
    for verifier, name in [(users, "matching-service"), (services, "shipper")]:
        try:
            verifier.verify(tokens[name]["accessToken"])
        except PlatformError as error:
            assert error.status_code == 401
        else:
            raise AssertionError("Unexpected audience accepted")
    assert request(TOKEN, grant("shipper") | {"password": uuid4().hex})[0] == 401
    assert (
        sql("SELECT count(*) FROM audit_log WHERE action='AUTH_LOGIN' AND outcome='DENIED'") == "1"
    )
    assert sql("SELECT count(*) FROM refresh_tokens") == "6"
    assert sql("SELECT count(*) FROM idempotency_keys") == "0"
    assert (
        sql("SELECT count(*) FROM audit_log WHERE actor_role='SERVICE' AND outcome='SUCCESS'")
        == "3"
    )
    check_limit()
    print("Six roles, three service clients, cross-audience denial and durable login audit: PASS")
    return tokens


def verify_sessions(tokens):
    user = tokens["shipper"]
    access = user["accessToken"]
    claims = jwt.decode(access, options={"verify_signature": False})
    private = load_pem_private_key((ROOT / "run/secrets/auth_issuer.pem").read_bytes(), None)
    expired = jwt.encode(
        claims | {"exp": claims["iat"] - 60},
        private,
        algorithm="RS256",
        headers={"kid": jwt.get_unverified_header(access)["kid"]},
    )
    forged = access[:-12] + ("A" if access[-12] != "A" else "B") + access[-11:]
    for invalid in (expired, forged, tokens["matching-service"]["accessToken"]):
        assert request(PROFILE, token=invalid)[0] == 401
    body = {"refreshToken": user["refreshToken"]}
    with ThreadPoolExecutor(max_workers=6) as pool:
        responses = list(pool.map(lambda _: request(REFRESH, body), range(6)))
    assert sorted(item[0] for item in responses) == [200, 401, 401, 401, 401, 401]
    replacement = next(item[1] for item in responses if item[0] == 200)
    assert request(REFRESH, body)[0] == 401
    headers = {"Idempotency-Key": str(uuid4())}
    assert request(LOGOUT, body, tokens["admin"]["accessToken"], headers)[0] == 403
    for _ in range(2):
        assert request(LOGOUT, body, access, headers)[0] == 204
    assert request(REFRESH, {"refreshToken": replacement["refreshToken"]})[0] == 401
    assert request(REFRESH, {"refreshToken": tokens["admin"]["refreshToken"]})[0] == 200
    digest = sha256(body["refreshToken"].encode()).hexdigest()
    assert (
        sql(
            f"SELECT count(*) FROM refresh_tokens WHERE token_hash='{digest}' "
            "AND revoked_at IS NOT NULL"
        )
        == "1"
    )
    assert (
        sql("SELECT count(*) FROM audit_log WHERE action='AUTH_LOGOUT' AND outcome='SUCCESS'")
        == "1"
    )
    print(
        "Expired, forged, wrong audience: 401. Concurrent refresh: 1 success, 5 denied. "
        "Logout ownership, replay, chain revocation and independent session: PASS"
    )
    return replacement


def verify_secrets(tokens):
    key = (ROOT / "run/secrets/auth_issuer.pem").read_bytes()
    secrets = [key, *key.splitlines()[1:-1]]
    secrets.extend(p.read_bytes().strip() for p in (ROOT / "run/secrets").glob("auth*.secret"))
    secrets.extend(p.read_bytes().strip() for p in (ROOT / "run/auth-seed").glob("*.secret"))
    secrets.extend(
        v.encode() for pair in tokens.values() for v in pair.values() if isinstance(v, str)
    )
    logs = compose("logs", "--no-color").encode()
    containers = compose("ps", "-aq").splitlines()
    for container in json.loads(run("docker", "inspect", *containers)):
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        mounts = {mount["Destination"] for mount in container["Mounts"]}
        assert ("/run/secrets/auth_issuer.pem" in mounts) == (service == "auth-service")
        if service != "traefik":
            assert not container["HostConfig"]["PortBindings"]
        logs += json.dumps(container["Config"]["Env"]).encode()
    assert not any(secret in logs for secret in secrets)
    assert sql("SELECT count(*) FROM audit_log WHERE detail <> '{}'::jsonb") == "0"
    assert sql("SELECT count(*) FROM refresh_tokens WHERE token_hash !~ '^[0-9a-f]{64}$'") == "0"
    image = PROJECT + "-auth:0.2.0"
    source = run(
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        image,
        "python",
        "-c",
        "from pathlib import Path; print(any(b'-----BEGIN PRIVATE KEY-----' "
        "in f.read_bytes() "
        "for f in Path('/app').rglob('*') if f.is_file()))",
    )
    assert source == "False"
    assert not any(
        secret in run("docker", "image", "inspect", image).encode()
        for secret in [key, key.splitlines()[1]]
    )
    print(
        "No credential matches in container logs. Audit details empty, SHA-256-only refresh rows, "
        "no private PEM in image application files: PASS"
    )


def gate():
    override = b"""services:
  auth-schema:
    command: [python, -c, "raise SystemExit(17)"]
    image: python:3.12.16-slim
    depends_on: !reset {}
  auth-service:
    image: python:3.12.16-slim
    depends_on: !override
      auth-schema: {condition: service_completed_successfully}
"""
    base = [x if x != PROJECT else PROJECT + "-gate" for x in COMPOSE] + ["-f", "-"]
    try:
        result = subprocess.run(
            [*base, "up", "-d", "--wait", "--no-build", "auth-service"],
            input=override,
            capture_output=True,
            timeout=90,
        )
        assert result.returncode != 0
        rows = [
            json.loads(line)
            for line in run(*base, "ps", "-a", "--format", "json", stdin=override).splitlines()
        ]
        assert any(r["Service"] == "auth-schema" and r["ExitCode"] == 17 for r in rows)
        replicas = [r for r in rows if r["Service"] == "auth-service"]
        assert len(replicas) == 2 and all(r["State"] == "created" for r in replicas)
        print("Migration failure exit 17 blocked both issuers: PASS")
    finally:
        run(*base, "down", stdin=override)


def main():
    os.chdir(ROOT)
    os.environ.update(
        FREIGHT_ENV="lab",
        FREIGHT_LAB_STUBS="0",
        FREIGHT_HTTP_PORT="28080",
        FREIGHT_HTTPS_PORT="28443",
        AUTH_PUBLIC_ORIGIN=ORIGIN,
        AUTH_UID=str(os.getuid()),
        AUTH_GID=str(os.getgid()),
    )
    os.umask(0o077)
    print("Commit", run("git", "rev-parse", "HEAD"), "project", PROJECT, flush=True)
    run(sys.executable, "scripts/prepare_core.py")
    run(sys.executable, "scripts/prepare_auth.py")
    try:
        compose("build", "auth-schema")
        records = start_without_consul()
        print("Consul passing:", records)
        seed()
        verify_routes()
        tokens = verify_grants()
        tokens["replacement"] = verify_sessions(tokens)
        start = time.monotonic()
        compose("restart", "consul")
        wait_ready(records)
        print(f"Consul restart and HTTPS recovery: {time.monotonic() - start:.2f}s")
        verify_secrets(tokens)
        verify_shutdown(records, tokens["replacement"]["accessToken"])
        gate()
    finally:
        compose("down")
        print("Isolated stack stopped, named volumes retained")


if __name__ == "__main__":
    main()
