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

The internal `/degraded/shipments/{id}` endpoint returns 503 with tracking
status `DELAYED`. The optional `infra/compose/edge-auth.yml` overlay follows
the Auth overlays and protects only `GET /api/v1/users/me` for the T05 demo.
Disable lab stubs for this demo. T12 owns the wider gateway routing policy.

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
