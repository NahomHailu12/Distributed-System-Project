# Auth · T04 Tier 1

Python 3.12, Django 5, DRF and PostgreSQL 16. The service uses
`freight-platform==0.2.0` from this checkout. Its only Django connection
targets `auth_db`. The Auth overlay uses its own Consul constraint and
routes. The T03 stack keeps its opt-in lab stubs.

## Setup and startup order

From the repository root, use an isolated Python 3.12 environment.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r services/auth/requirements.txt
```

For direct development, provide the values in `infra/config/base.env` to the
process. Set `AUTH_PUBLIC_ORIGIN` to the trusted public HTTPS origin including
the gateway port when it differs from 443. Set
`AUTH_DB_HOST`, `AUTH_DB_PORT`, `AUTH_DB_USER`, `AUTH_ALLOWED_HOSTS`
(comma-separated) and `AUTH_INSTANCE` for the environment. The database
name is fixed. Use private files with mode 0600 and an owner-only directory.
Set `AUTH_DB_PASSWORD_FILE`, `AUTH_DJANGO_SECRET_FILE` and, only for key
registration and the issuer, `AUTH_SIGNING_KEY_FILE`. Keep the issuer key
separate from Traefik's gateway key. Generate a new key once for a fresh lab.

```sh
umask 077
mkdir -p run/auth-seed run/secrets
export AUTH_DJANGO_SECRET_FILE="$PWD/run/secrets/auth_django.secret"
export AUTH_SIGNING_KEY_FILE="$PWD/run/secrets/auth_issuer.pem"
test -e "$AUTH_DJANGO_SECRET_FILE" || openssl rand -hex 48 > "$AUTH_DJANGO_SECRET_FILE"
test -e "$AUTH_SIGNING_KEY_FILE" || openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "$AUTH_SIGNING_KEY_FILE"
```

1. Start PostgreSQL and run T03's `auth-migrate` monitoring bootstrap when
   using Compose. It creates or updates `freight_monitor`. The schema owner
   needs permission to install `citext` and create tables in `auth_db`.
2. Run `python services/auth/manage.py platform_migrate` once with the
   migration credentials. This applies the shared tables and Auth migrations.
   Repeat runs are safe. The opt-in Compose job below runs this step after
   the monitoring job. A future replica must depend on successful completion
   of `auth-schema`.
3. Use an application login scoped to `auth_db`, with schema usage, read
   access to users and signing keys, row-lock privileges on identities,
   read/write access to refresh and
   idempotency rows, and INSERT/SELECT on `audit_log` plus usage of its
   sequence. Provision separate credentials for seeding and key registration.
   Switch `AUTH_DB_USER` and `AUTH_DB_PASSWORD_FILE` for each process.
4. Seed synthetic identities from nine private files named
   `<name>.secret`. The user names are `shipper`, `truck_owner`, `broker`,
   `customs`, `finance` and `admin`. The clients are `matching-service`,
   `escrow-service` and `shipment-event-service`. Use independent values.
   A repeat preserves credentials and active flags. Pass
   `--rotate-credentials` only for an intentional rotation of all nine.
5. Register the public key once. Its stable kid is the SHA-256 fingerprint
   of the DER SubjectPublicKeyInfo. Registration and issuance reject a
   mismatch. Start Gunicorn only after those steps succeed.

```sh
FREIGHT_ENV=lab python services/auth/manage.py seed_auth --secrets-dir run/auth-seed
python services/auth/manage.py register_signing_key
gunicorn --chdir services/auth --bind 127.0.0.1:8000 --worker-class gthread \
  --workers 4 --threads 5 freight_auth.wsgi:application
```

The loopback command is for direct development. For a private deployment,
bind to the internal network. `/health` reports liveness and `/ready`
checks Auth's database. The WSGI entrypoint validates the signing key.

### Compose lab

On a trusted Compose host, run from the repository root. The setup commands
preserve existing credentials. The migration job uses the T03 bootstrap
password to apply `platform_migrate`, register the public key from
`auth_issuer.pub` and grant the runtime role. `prepare_auth.py` derives that
file from the existing issuer key. Both replicas wait for the schema job,
validate the active key and have only SELECT on `signing_keys`. Only the
issuers mount the private key. The explicit seed command runs with
lab credentials and a separate read-only seed directory.

```sh
umask 077
export FREIGHT_ENV=lab FREIGHT_LAB_STUBS=0
export FREIGHT_HTTP_PORT=28080 FREIGHT_HTTPS_PORT=28443
export AUTH_PUBLIC_ORIGIN=https://localhost:28443
export AUTH_UID="$(id -u)" AUTH_GID="$(id -g)"
python scripts/prepare_core.py
python scripts/prepare_auth.py
auth_compose() {
  docker compose -p freight-auth-lab --profile core -f infra/compose/docker-compose.yml \
    -f infra/compose/auth-migrate.yml -f infra/compose/auth.yml "$@"
}
auth_compose build auth-schema
auth_compose up -d --wait auth-service traefik
auth_compose run --rm --no-deps auth-seed
python scripts/auth_demo.py --port 28443
python scripts/auth_demo.py --port 28443 --service
auth_compose down
```

Auth starts when its schema is ready, even if Consul is unavailable. The
shared registrar retries every second and reconciles registrations after
Consul restarts. Hostname resolution retries twice at 200 ms intervals.
On SIGTERM the supervisor sets a private flag shared by the workers, so
`/ready` returns 503. It deregisters, waits five seconds for routing to
converge, then signals Gunicorn to drain in-flight requests for up to 30
seconds. Compose grants 50 seconds for the entire sequence.

## HTTP contract

The demo pipes JSON to curl on stdin, checks the gateway certificate and
verifies the response with `JwksCache` and `TokenVerifier`. It prints only
the verification result, audience, claim names and lifetime.

JSON bodies are limited to 64 KiB. Auth errors use the shared timestamp, status,
error, correlationId and message envelope. A1 and A2 return `accessToken`,
`refreshToken` and `expiresIn` (900 seconds). Each JWT has an RS256 kid,
`iss=freight-auth`, `aud=freight-api`, UUID sub, one role, iat, exp and
a fresh jti. The shared verifier uses five seconds of clock leeway.

| Endpoint | Input | Result |
| --- | --- | --- |
| A1 POST /api/v1/auth/token | grant_type=password, username, password | 200, 400 unsupported grant, 401 invalid credentials |
| A1 POST /api/v1/auth/token | grant_type=client_credentials, client_id, secret | 200 with accessToken and expiresIn (300 seconds), 401 invalid client |
| A2 POST /api/v1/auth/refresh | refreshToken | 200 with a new pair, 401 for invalid, disabled, expired or revoked credentials |
| A3 POST /api/v1/auth/logout | Bearer, Idempotency-Key, refreshToken | 204, 401 invalid bearer, 403 foreign session, 400 invalid key, 422 mismatched replay |
| A5 GET /api/v1/users/me | Bearer | 200 with id, username and role, 401 for a rejected principal |
| A4 GET /.well-known/jwks.json | Public | ACTIVE and RETIRING public RSA keys, 30-second cache |
| A10 GET /.well-known/openid-configuration | Public | Issuer, trusted token, refresh and JWKS URLs, grants and RS256 |

Service tokens use `freight-internal`, client ID as sub and `["SERVICE"]`.
Only user tokens with `freight-api` can access A3 and A5. The A1 router uses
the default Traefik rate limiter, ten requests per minute per source IP with
a burst of ten. Its 429 is plain text. The load-test template stays separate.
The Auth overlay publishes only the six method/path combinations above.
Neither health endpoint is a public route.

The seed names `customs` and `finance` map to LLD §2.6 roles
`CUSTOMS_AGENT` and `FINANCE_OFFICER`. The other roles are SHIPPER,
TRUCK_OWNER, BROKER and ADMIN. The profile is a minimal projection for
review. The service ignores caller identity headers. A missing or
mismatched signing key fails closed. See the
[issuance ADR](../../docs/adr/0001-auth-token-idempotency.md).

Refresh tokens last seven days. Each login creates a new session UUID.
Rotation locks the user and the presented row, links the replacement and
revokes the old token in one transaction. Logout takes the same locks and
revokes every remaining token in that session, even when given an earlier
link. Other sessions survive. Existing access tokens expire independently.
The platform writes success audits in the transaction and denial audits after
rollback. Failed logins have an anonymous actor.

## Verification

Install the workspace test extras from the repository root.

```sh
python -m pip install -r services/auth/requirements-test.txt
export FREIGHT_TEST_POSTGRES_DSN='postgresql:///auth_db?host=/path/to/private/socket'
python -m pytest -q -rs
python -m coverage run --source=services/auth/freight_auth -m pytest -q services/auth/tests
python -m coverage report --fail-under=80
ruff check .
ruff format --check services/auth scripts/*auth*.py
python services/auth/manage.py makemigrations --check --dry-run
```

Use a disposable PostgreSQL 16 database with permission to create schemas
and install citext. The test fixture creates and drops a unique schema per
module. Without a DSN for `auth_db`, the database tests skip.

For the live checks, unset the test DSN and run the two isolated projects
sequentially. Both scripts stop their stacks and retain named volumes.

```sh
unset FREIGHT_TEST_POSTGRES_DSN
python -u scripts/auth_smoke.py
bash scripts/smoke-test.sh --cached
npx --yes @redocly/cli@1.25.0 lint contracts/openapi/auth.yaml
```

The Codespace baseline at `78c66e1` passed 182 tests with 11 skips. At
`3e726fb`, the PostgreSQL 16 suite passed 195 with 11 skips (one RabbitMQ
test and ten live T03 tests). Auth passed 33 tests with 89% coverage.
Platform passed 140 with one skip and 92% coverage. Django checks,
schema consistency, image pins, Ruff lint and Auth formatting passed.
The repository-wide format check flagged pre-existing files. Redocly
reported zero errors and four warnings (license, localhost and two public
GET operations without 4xx responses). A clean export with the corrected
workspace dependencies passed `make test` with 134 passes and 72 skips
without live fixtures.

The T03 full-profile smoke at `3e726fb` passed 32 tests with no skips in
117.24 seconds including startup. Kill and pause converged in 4.263 and
3.932 seconds. Consul restored all nine monitoring targets. Both stubs
reported positive cAdvisor samples.

The final T04 run at `436d86b` used two passing Auth replicas and disabled
lab stubs. A1 issued and verified six user and three service tokens over
HTTPS. The separate IP burst took 0.75 seconds. Requests 11 and 12 got 429
despite spoofed forwarding headers. A second IP got 200. Six concurrent
refreshes returned one 200 and five 401 responses. Consul and HTTPS
recovered in 5.48 seconds after restart. A forced migration exit 17 left
both issuers in the created state. Both isolated stacks were stopped and
their volumes retained. Codespace evidence is in
`results/t04-3e726fb/auth-retry.txt`, `t03.txt`, the coverage reports and
`openapi.txt`. Earlier failed probe runs are retained for diagnosis.

## Handoff

T05 should use A4 with the shared cache and `freight-api` verifier. T24
should request client credentials from A1, refresh at about 80% of the
300-second lifetime and verify `freight-internal` locally. T12 owns the
full gateway chain. Schedule the platform's hourly idempotency purge
when deploying. Tier 2 covers A6–A9,
revocation on refresh reuse and automated signing-key rotation. Verification
and JWKS already support RETIRING keys until their optional retirement
deadline. Only ACTIVE keys can sign new tokens.
