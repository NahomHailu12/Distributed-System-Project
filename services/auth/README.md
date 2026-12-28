# Auth · T04 Subtask 1

Python 3.12, Django 5, DRF and PostgreSQL 16. The service uses
`freight-platform==0.2.0` from this checkout. Its only Django connection
targets `auth_db`. The T03 gateway still routes the lab stubs.

## Setup and startup order

From the repository root, use an isolated Python 3.12 environment.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r services/auth/requirements.txt
```

Provide the values in `infra/config/base.env` to the process. Set
`AUTH_DB_HOST`, `AUTH_DB_PORT`, `AUTH_DB_USER`, `AUTH_ALLOWED_HOSTS`
(comma-separated) and `AUTH_INSTANCE` for the environment. The database
name is fixed. Use private files with mode 0600 and an owner-only directory.
Set `AUTH_DB_PASSWORD_FILE`, `AUTH_DJANGO_SECRET_FILE` and, only for key
registration and the issuer, `AUTH_SIGNING_KEY_FILE`. Keep the issuer key
separate from Traefik's gateway key. Generate a new key once for a fresh lab.

```sh
umask 077
mkdir -p run/secrets/auth-seed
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
   access to users and signing keys, read/write access to refresh and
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
python services/auth/manage.py seed_auth --secrets-dir run/secrets/auth-seed
python services/auth/manage.py register_signing_key
gunicorn --chdir services/auth --bind 127.0.0.1:8000 --worker-class gthread \
  --workers 4 --threads 5 freight_auth.wsgi:application
```

The loopback command is for direct development. For a private deployment,
bind to the internal network. `/health` reports liveness and `/ready`
checks Auth's database. The WSGI entrypoint validates the signing key.

### Optional migration job

On a trusted Compose host, prepare the T03 secrets with
`python scripts/prepare_core.py` and provision `run/secrets/auth_django.secret`.
This overlay uses the existing bootstrap password for the migration job only.
It creates no web replicas and publishes no ports. Run from the repository root.

```sh
docker compose -f infra/compose/docker-compose.yml -f infra/compose/auth-migrate.yml \
  --profile core up -d --build auth-schema
docker compose -f infra/compose/docker-compose.yml -f infra/compose/auth-migrate.yml \
  --profile core wait auth-schema
```

## HTTP contract

JSON bodies are limited to 64 KiB. Errors use the shared timestamp, status,
error, correlationId and message envelope. A1 and A2 return `accessToken`,
`refreshToken` and `expiresIn` (900 seconds). Each JWT has an RS256 kid,
`iss=freight-auth`, `aud=freight-api`, UUID sub, one role, iat, exp and
a fresh jti. The shared verifier uses five seconds of clock leeway.

| Endpoint | Input | Result |
| --- | --- | --- |
| A1 POST /api/v1/auth/token | grant_type=password, username, password | 200, 400 unsupported grant, 401 invalid credentials |
| A2 POST /api/v1/auth/refresh | refreshToken | 200 with a new pair, 401 for invalid, disabled, expired or revoked credentials |
| A3 POST /api/v1/auth/logout | Bearer, Idempotency-Key, refreshToken | 204, 401 invalid bearer, 403 foreign session, 400 invalid key, 422 mismatched replay |
| A5 GET /api/v1/users/me | Bearer | 200 with id, username and role, 401 for a rejected principal |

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
python -m pip install './libs/platform[full,test]' PyYAML==6.0.3 ruff==0.8.4
export FREIGHT_TEST_POSTGRES_DSN='postgresql:///auth_db?host=/path/to/private/socket'
python -m pytest -q -rs
python -m coverage run --source=services/auth/freight_auth -m pytest -q services/auth/tests
python -m coverage report --fail-under=40
ruff check .
ruff format --check services/auth
python services/auth/manage.py makemigrations --check --dry-run
```

Use a disposable PostgreSQL 16 database with permission to create schemas
and install citext. The test fixture creates and drops a unique schema per
module. Without a DSN for `auth_db`, the database tests skip.

Codespace results on Python 3.12.16 and PostgreSQL 16.2, using a private
Unix socket. The baseline passed 125 tests with 48 skips without PostgreSQL
and 162 with 11 skips with PostgreSQL. The combined run passed 182 with
11 skips (one RabbitMQ test and ten live Compose tests). Auth passed all
20 tests with 95% statement coverage against the 40% target. Six concurrent
refreshes produced one 200 and five 401 responses. Django checks, migration
consistency, Ruff lint and Auth formatting passed. Workspace formatting
flagged existing files outside Auth. The Compose overlay passed config and
image-pin checks. Its image build and live startup await deployment testing.

## Handoff

Subtask 2 covers client credentials, public JWKS and discovery, Consul,
Traefik, per-IP limits, OpenAPI and the Auth CI workflow. Schedule the
platform's hourly idempotency purge when deploying. Tier 2 covers A6–A9,
revocation on refresh reuse and overlapping signing-key rotation.
