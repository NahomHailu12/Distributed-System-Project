# T05 Edge Auth

Traefik calls the internal `/verify` endpoint before forwarding a protected
request. The service verifies RS256 signatures using public keys from Auth.
It accepts user tokens issued by `freight-auth` for `freight-api` and returns
the verified ID, role and correlation ID. The gateway replaces incoming
identity headers with these values. Edge Auth needs no signing key or database.

Set `FREIGHT_JWKS_URL` to the issuer's `/.well-known/jwks.json` endpoint and
`INFRA_CONSUL_URL` to the Consul origin. Each replica registers its private
listener on port 8000. Consul checks `/ready` and Prometheus scrapes `/metrics`.

A valid request returns 200. Invalid credentials return 401. When the
required public key is unavailable, the service returns 503 with
`AUTH_UNAVAILABLE`. A cold replica stays reachable to return this response.
Known keys remain usable during an issuer outage. Each worker fetches keys
at startup and refreshes only for an unknown key ID, at most once per 30
seconds. The worker caches up to 10,000 verified identities by token digest.
A cache hit requires an unexpired token and the same public key. During the
five-second clock tolerance after expiry, the verifier checks the signature
again. A successful refresh that removes a key invalidates its cached
identities on next use.

## Readiness and routing

`/ready` measures whether the replica can handle verification requests.
It returns 200 during JWKS initialization so Traefik can relay the structured
503 when no key is available. A cold replica can return that error even
while its peer has a usable key. A missing token still gets 401. The
`jwks_age_seconds` gauge is NaN until the first successful fetch.

Traefik resolves `edge-auth:8000` through Docker DNS. Consul checks each
replica every two seconds, but its passing list does not control ForwardAuth.
Stopped containers leave Docker DNS. A running unhealthy or hung replica
can still receive requests. An existing connection can also fail during
shutdown. Traefik 3.7.14 uses a 30-second ForwardAuth HTTP client timeout
and exposes no per-middleware timeout. A transport failure can surface as
a gateway error. T12 needs a health-aware intermediary if routing must
exclude unhealthy or cold replicas.

On SIGTERM or SIGINT, the server marks `/ready` as 503 before Uvicorn
stops accepting requests and drains in-flight work for up to 30 seconds.
Lifespan cleanup deregisters the replica. Compose allows 40 seconds total.

## Route coverage

The optional `infra/compose/edge-auth.yml` overlay follows the Auth overlays
with lab stubs disabled. It protects `GET /api/v1/users/me` (A5) and
`POST /api/v1/auth/logout` (A3). Auth independently verifies the bearer
token. Token issuance (A1), refresh (A2), JWKS (A4), discovery (A10)
and health checks skip ForwardAuth. T12 owns the domain routes and the
fallback to `/degraded/shipments/{id}`, which returns 503 with tracking
status `DELAYED`.

The smoke runner adds a separate protected `/__t05/ping` route backed by
Traefik itself. This isolates ForwardAuth from the profile backend, which
also goes offline when Auth stops. The runner verifies 200 with warm keys,
503 `AUTH_UNAVAILABLE` with cold keys and 200 after recovery through HTTPS.
It also checks the profile endpoint after Auth returns.

## Local checks without Docker

Run from the repository root with Python 3.12 or later.

```sh
python -m pip install -r services/edge-auth/requirements-test.txt
python -m pytest -q services/edge-auth/tests
```

The tests use generated signing keys and a loopback HTTP server. For live
gateway, Consul, outage and replica failover checks, use a trusted Linux
Codespace or CI runner with Docker Compose and a fresh checkout.

```sh
python -m pip install -r services/auth/requirements-test.txt -r services/edge-auth/requirements-test.txt
python -u scripts/edge_smoke.py
```

The runner uses a unique Compose project, loopback ports 28080 and 28443,
and the repository's lab secret preparation scripts. It stops its own
project after the checks and retains persistent data.
