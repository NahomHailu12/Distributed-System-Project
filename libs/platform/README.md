# Freight platform foundation

This package supplies the T02 errors, correlation, logging, health, audit,
idempotency, events, workers, authentication, pagination and metrics utilities.
It targets Python 3.12. Install it from this directory with
`python -m pip install -e ".[drf]"` for Django/DRF integration, or use the
`django` extra for Django alone. The core error and logging modules use the
standard library.

## Django integration

Add `freight_platform.correlation.CorrelationMiddleware` near the start of
`MIDDLEWARE`. It accepts `X-Correlation-Id` values of 1–128 visible ASCII
characters and generates a UUID when the header is absent or invalid. The ID
is available as `request.correlation_id` and through `get_correlation_id()`.
Use `correlation_headers()` when forwarding an outbound request. The context
is reset after the response or an exception. Streaming iterators reactivate it
while producing each chunk and during cleanup. Django can adapt this synchronous
middleware under ASGI.

For work that must outlive a request, use `create_detached_task(coroutine)`
from `freight_platform.correlation` inside a running event loop. It starts the
task with an empty context, including no inherited authentication or correlation
state. The caller must retain the task and handle its completion and errors.
Ordinary `asyncio.create_task()` inherits the current request context.

Async streaming responses close their underlying iterator when Django's ASGI
sender closes the response iterator on disconnect. Async callers closing a
response explicitly can `await response.aclose()` before `response.close()` to
wait for cleanup. Synchronous `close()` schedules cleanup when called on an
event-loop thread. With a WSGI file wrapper, `FileResponse` is left intact for
native file handling. The completion log then measures time to response headers,
since the server sends the file directly.

Raise `PlatformError("ALREADY_AWARDED", "load already awarded", 409)` in a
DRF view and set `REST_FRAMEWORK["EXCEPTION_HANDLER"]` to
`freight_platform.errors.drf_exception_handler`. Non-DRF views can return
`error.to_json_response()`. The response follows LLD §2.3 with `timestamp`,
`status`, `error`, `correlationId` and `message`. Only expose messages safe for
clients. An error created outside a request receives a fallback UUID when no
request ID is active. The DRF adapter also normalizes handled standard exceptions,
including validation errors, while retaining DRF's status and response headers.

## JSON logging

Configure a logging handler with `freight_platform.logging.JsonFormatter`.
For example, the formatter entry in a Django `LOGGING` dictionary can be
configured as follows.

```python
"formatters": {
    "json": {
        "()": "freight_platform.logging.JsonFormatter",
        "service": "matching",
        "instance": INSTANCE_ID,
    },
}
```

Attach the formatter to the handlers for application and Django logs. Configure
server access logging separately if the server uses its own logging configuration.
The middleware emits a completion log through `freight_platform.request`.
The JSON keys follow LLD §8.12 exactly. Set `request.caller` to a safe caller
identifier in authentication middleware when available, or supply `caller` in
logging `extra`. Supply `status` and `duration_ms` in `extra` when known. Routes
come from Django's resolver template and never from the raw request path.
Unavailable values are `null`. Logs outside a request get a generated ID unless
the log record carries a request with an ID. Use `log_client_call()` to emit
outbound logs with `target`, `attempts` and the call duration.

The formatter and middleware install a chained log-record factory that snapshots
request metadata at record creation. A filter on `django.request` also snapshots
request-bearing records emitted after middleware returns. Deferred formatting
and `QueueHandler` retain the original ID and route. Install
`install_log_record_context()` before any
request logging if configuring a different logging setup. Avoid replacing the
record factory afterward without reinstalling the context capture.

The LLD schema has no message, severity or exception field. These are omitted
from the JSON output pending an approved schema change.

## Health endpoints

Include the patterns in the service URL configuration.

```python
from freight_platform.health import ShutdownState, health_urlpatterns

shutdown_state = ShutdownState()
urlpatterns = [*health_urlpatterns(shutdown_state)]
```

`GET /health` reports process liveness without checking dependencies.
`GET /ready` executes `SELECT 1` against the default Django database and returns
503 if the check fails or shutdown has begun. No downstream service or broker
is checked, so a RabbitMQ outage alone does not make shipment-event unready.
The hosting service must call `shutdown_state.begin_shutdown()` on the **same
state object in every worker** before beginning graceful shutdown. Arrange a
pre-drain step in the deployment controller that delivers this notification to
each worker through an IPC or shared-state mechanism, waits for acknowledgement,
and then sends Gunicorn `SIGTERM`. A single HTTP request to a load-balanced worker
does not notify all workers. The application must implement that notification
mechanism and restrict access to it.

Gunicorn's `worker_exit` runs after worker exit and `worker_int` covers SIGINT
or SIGQUIT. Neither provides an early SIGTERM callback. A custom worker can
intercept its version-specific `handle_exit` method, but that requires pinning
and testing Gunicorn internals. No Gunicorn hook or cross-worker notification is
installed by this library. See [Gunicorn hooks](https://gunicorn.org/reference/settings/#server-hooks)
and [signals](https://gunicorn.org/signals/). A custom `database_check` may be
supplied for a service with a different local database alias.

The LLD does not prescribe health response bodies. This library proposes
`{"status":"ok"}` for liveness and `{"status":"ready"}` or
`{"status":"not_ready"}` for readiness. These bodies are local design choices
for review. HEAD is also supported by the Django views.

## Validation

From the repository root, install Django and pytest for tests and the `drf`
extra to exercise the optional DRF adapter. Run
`python -m pytest -q libs/platform/tests` and `python -m ruff check .`.

## Idempotency and audit

Install the `drf` extra and use PostgreSQL at its default READ COMMITTED
isolation level. Each service owns its own `idempotency_keys` and `audit_log`
tables as specified in LLD sections 2.5 and 3. This package uses those tables
directly. Their creation and database grants belong to the service migrations.
The application role should have INSERT and SELECT on `audit_log`, with no
UPDATE or DELETE permission.

Place `AuditMiddleware` after `CorrelationMiddleware` in `MIDDLEWARE`.
Label each mutating view with its domain action and resource type. Apply
`idempotent` outside `audited` so a replay does not create another audit row.

```python
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView
from rest_framework.response import Response
from freight_platform.audit import audit_action, audited, set_audit_resource
from freight_platform.idempotency import idempotent


def authorize_create_load(request):
    if request.user.role != "SHIPPER":
        raise PermissionDenied()


@audit_action("LOAD_CREATE", "load")
class CreateLoad(APIView):
    @idempotent(authorize=authorize_create_load)
    @audited
    def post(self, request):
        # Create the load using the same database transaction.
        load = create_load(request.data, request.user)
        set_audit_resource(request, load.id)
        return Response({"id": str(load.id)}, status=201)
```

Every idempotent endpoint must supply an authorization callback. It runs inside
the transaction before lookup or execution and again immediately before replay.
For PostgreSQL permissions, use appropriate row locks held through the decision
when revocation must serialize with the operation. A callback alone cannot
prevent a revocation after the final check or coordinate external permissions. Check current
object access in this callback, using the route arguments when needed. Return
False or raise a permission exception on denial. The decorator passes
`(request, *args, **kwargs)`. For `execute_idempotent`, pass
`authorize=callable` accepting the request. Without a callback, existing
responses are not replayed and the library returns 403. A callback that only
checks the role is insufficient for an endpoint with object-level permissions.

For an existing resource, pass `resource_kwarg="load_id"` to
`audit_action`. Use `set_audit_resource` for a newly created UUID and, when
needed, a verified `on_behalf_of` UUID. Audit detail accepts only this explicit
identifier. It never copies request bodies, query strings or authorization
headers. The authenticated principal must expose a UUID `pk` and a
`role` from the LLD role set. Service principals with text client IDs need a
stable UUID mapping in the service's authentication adapter.

For a non-idempotent endpoint such as token issuance, use `audited` without
`idempotent`. Never cache token responses. For M8, perform the state-dependent I1 check only for a new operation,
inside the operation callback after the idempotency claim. A replay must not
repeat a preflight that rejects the state changed by the original award.
Keep the I1 call within the specified 300 ms budget without retries.
This places the bounded call inside the local transaction. If deployment policy
requires remote calls outside transactions, the service owner must design a
replay-aware preflight protocol. External checks cannot be made atomic with the
local database transaction. The operation must return a DRF
JSON Response and perform its database writes on the same alias. Insert the
success audit with `audit_success` inside the operation. External side effects
are outside the transaction guarantee.

The key must be 8–64 printable characters. The hash uses compact, sorted JSON.
Reusing a key for a different body, method or path returns 422. Replay returns
the stored status and JSON body. Returned 4xx responses and raised
`PlatformError` 4xx responses are stored after rolling back business writes.
Other exceptions and 5xx responses leave the key available for retry.
Do not use query parameters to change a mutation's
meaning. The service's hourly job should call `purge_expired_idempotency` to
remove rows older than 24 hours.

The middleware inserts denied and failed attempts after the view transaction
ends. `FREIGHT_AUDIT_DATABASE_ALIAS` defaults to `default` and may name a
separate autocommit connection to the same service database. A failure audit
requires autocommit and raises if the connection is still in a transaction.
Unlabelled views are not audited, so every write view must be labelled and
wrapped or explicitly call `audit_success` inside its business transaction.

### PostgreSQL tests

Install the `full` and `test` extras with `python -m pip install -e ".[full,test]"`
from `libs/platform`. Set `FREIGHT_TEST_POSTGRES_DSN` to a disposable PostgreSQL database with
permission to create schemas, then run
`python -m pytest -q libs/platform/tests`. The integration tests create and
drop a uniquely named schema. Without the variable, those tests are skipped.

## Full platform installation

Install `python -m pip install -e ".[full,test]"` from `libs/platform`.
Use Python 3.12, Django 5, PostgreSQL 16 and RabbitMQ 3.13. The existing
foundation-only extras remain available.

Add `freight_platform.apps.FreightPlatformConfig` to `INSTALLED_APPS`.
Run `python manage.py platform_migrate` in a one-shot migration container.
It discovers and applies the platform and service migrations through Django.
Configure service replicas to depend on successful completion of that container.
Do not run migrations in replica entrypoints. A migration error propagates
and makes the command exit unsuccessfully. Services with pre-existing common
tables must reconcile their migration history before adopting the initial
platform migration.

Migration `0002_forward_only` adds an irreversible guard after the initial
tables. Apply it in the normal one-shot migration job before running services.
The existing `0001_initial` is unchanged for installations that already applied
it. An installation still on 0001 remains reversible until 0002 is applied.
Use a forward migration to repair schema changes.

## Events and workers

Insert the outbox row within the same database transaction as the business write.

```python
from django.db import transaction
from freight_platform.outbox import emit_event

with transaction.atomic():
    # Write the load in this transaction.
    emit_event(
        "load.cancelled",
        "matching",
        {"loadId": str(load.id), "shipperId": str(load.shipper_id), "reason": "SHIPPER"},
        "matching.events",
    )
```

The envelope includes the correlation ID from the request context. Supply
`event_id` for deterministic timer events. The LLD event types and data fields
are validated. Run `python manage.py run_outbox_publisher` as a separate
worker. Set `FREIGHT_AMQP_URL_FILE` to the path of the broker URL secret.
The publisher uses mandatory persistent messages, confirms, batches of 100,
and 200 ms polling. Publication can be repeated after a crash before the
database commit. Consumers must deduplicate.

An unroutable event remains unsent and its attempt count increases. The
publisher continues to later rows, including across batches, and retries the
unroutable event on subsequent polls. Monitor these warnings and unsent rows.
Provision a durable route for `reconciliation.mismatch` if its alerting or
finance integration requires delivery. A confirmed unroutable message is never
marked sent. Broker outages still stop the current publication pass.

Event validation follows the LLD event tables. The frozen JSON schemas belong
to T11 and must be checked against this validation once available. Dispute
reasons are free text. Producers must exclude names and credentials from that
text and other metadata. The validator rejects obvious credential patterns but
cannot identify every secret in arbitrary text.

Load the LLD broker definitions at broker startup, or explicitly call
`declare_topology(channel)` during provisioning. Run a consumer with
`python manage.py run_consumer escrow.q.in myservice.handlers.handle_event`.
The handler accepts `(event, using)` and must use that database alias for
all writes. The processed-event marker and handler run in one transaction.
Acknowledgement follows commit. Failed deliveries are confirmed to the
2-second retry queue, then to the DLQ on the third failure. A failed transfer
leaves the original unacknowledged. Run workers under a supervisor to restart
them after connection loss. Queue ordering is best preserved with one consumer
per queue as specified by the LLD.

## Token verification

```python
from freight_platform.jwt import JwksCache, TokenVerifier

cache = JwksCache("http://auth-service/.well-known/jwks.json")
FREIGHT_TOKEN_VERIFIER = TokenVerifier(cache, audience="freight-api")
# Supply a callable returning an authenticated service principal from verified claims.
FREIGHT_TOKEN_PRINCIPAL_FACTORY = make_principal
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["freight_platform.authentication.BearerAuthentication"],
    "EXCEPTION_HANDLER": "freight_platform.errors.drf_exception_handler",
}
```

Use the configured internal JWKS address and `freight-internal` audience for
internal listeners. The cache refreshes on unknown key IDs at most once per
30 seconds. Known keys remain usable during an outage, while an unknown key
fails closed. A successful refresh replaces the key set. The LLD specifies no
time-based expiry for known keys. The principal factory owns stable actor UUID
mapping and authorization remains the service's responsibility.

At service startup, after configuration and before accepting traffic, call
`cache.initialize(attempts=3, retry_delay=30)`. It returns False if no usable
keys were loaded. Fail startup or keep the service unready and retry according
to the deployment policy. This call can block during retries. Do not run it
at module import time or in migration commands. In a prefork server initialize
in each worker after fork. Tests can inject the sleep function and clock.

## Keyset pagination

```python
from freight_platform.pagination import paginate

result = paginate(
    authorized_queryset,
    limit=request.query_params.get("limit", 20),
    cursor=request.query_params.get("cursor"),
    serialize=serialize_item,
)
```

The queryset must have `created_at` and a UUID or integer primary key.
Ordering is descending on both fields. Apply authorization and filters before
pagination. Cursors contain the last timestamp and primary key, and malformed
cursors raise a structured 400. Only forward navigation is specified.

## Metrics

```python
from freight_platform.metrics import PlatformMetrics

FREIGHT_PLATFORM_METRICS = PlatformMetrics(
    "matching",
    routes={"api/v1/loads"},
    callers={"escrow-service"},
    targets={"escrow"},
    instances={"escrow-1", "escrow-2"},
)
```

Add `freight_platform.metrics.MetricsMiddleware` to Django middleware.
Register `django_prometheus` and include `django_prometheus.urls` for scraping.
For django-prometheus request instrumentation, place
`django_prometheus.middleware.PrometheusBeforeMiddleware` first and
`django_prometheus.middleware.PrometheusAfterMiddleware` last in the middleware
list. The platform middleware supplies the LLD's bounded service, route, method,
status and caller labels alongside django-prometheus's standard instruments.
Configure finite route patterns, verified caller names, targets and replica
names from deployment configuration. Unknown routes and callers become
`other`. Use `record_upstream`, `set_breaker`, `set_replica`,
`record_edge`, and `set_queue_depth` from the relevant service adapters.
Call `bind_jwks_cache(cache)` to expose the age of the last successful refresh.
Pass the metrics object to `Consumer` for processing latency and retry
counts. Breaker values are closed 0, half-open 1, open 2. The LLD names the
upstream and edge counters and gauges. Additional HTTP, event and queue
instruments use the names in `metrics.py` and Prometheus default histogram
buckets. Set up Prometheus Python multiprocess collection for Gunicorn workers
according to its deployment instructions, or scrape each worker separately.

## Integration validation

Run `python -m pytest -q libs/platform/tests` from the repository root.
Set `FREIGHT_TEST_POSTGRES_DSN` to a disposable PostgreSQL database with
schema-creation privileges. For the opt-in broker test, set
`FREIGHT_TEST_AMQP_URL` to an **empty, disposable** RabbitMQ 3.13 vhost
whose name starts with `freight-test-`. The test declares and deletes the
LLD queues and exchanges in that vhost. Never point it at a shared broker.
Use `python -m coverage run --source=freight_platform -m pytest ...` and
`python -m coverage report --fail-under=80` for the library coverage gate.

### Forward-only policy and operational limits

The platform AppConfig rejects backward plans in Django's pre_migrate signal
before standard migrate executes operations. Direct MigrationExecutor use,
uninstalling the app, and manual SQL bypass this hook. Enforce forward-only
deployment permissions and prohibit bypasses in service deployment tooling.
Verify migration history against deployed artifacts before rollout. Existing
0001 installations apply 0002; fresh installations apply both. The migration
files must be included in the release. Never fake an initial migration without
checking the actual schema.

Outbox retry suppression is process-local, bounded to 4096 entries, and backs
off from 1 to 60 seconds. Restart or eviction resets suppression. Database scans
continue while rows are pending. A durable retry schedule would require a
forward migration. The LLD specifies no consumer for reconciliation.mismatch.
Mandatory publication therefore remains unsent until the owner supplies a route
or approves a different delivery policy. No route is invented here.

Retry publication is confirmed before acknowledging the original. A lost ack
can duplicate the retry and create separate attempt lineages. The LLD specifies
three attempts via the x-attempt header and does not define a global failure
counter. Successful business effects are deduplicated transactionally. Global
failure counting would require durable coordination and an agreed retention policy.

Internal JWKS caches default to AUTH_KEYS_UNAVAILABLE. For edge-auth configure
unavailable_code="AUTH_UNAVAILABLE" when constructing JwksCache.

The T11 event schemas are not yet available. Confirm required fields,
nullability, identifier formats, numeric bounds, timestamp formats, enums and
additional-property rules against the frozen schemas. Free-text credential
patterns are heuristic. Producers must exclude secrets and personal names.

## Shared typed configuration

`freight_platform.config` provides fail-fast, immutable, standard-library
configuration loading for platform services (T26 Phase 1, LLD §§8.10–8.11). It
replaces scattered `os.getenv()` calls with explicit startup validation and
prevents services from running with malformed ports, durations, URLs, or missing
secret files.

### Loading settings

Call `PlatformSettings.load()` explicitly at service startup (not at module
import time). Pass an isolated `Mapping[str, str]` in unit tests so tests never
mutate `os.environ`.

```python
from freight_platform.config import ConfigurationError, PlatformSettings, load_secret

try:
    settings = PlatformSettings.load()
    db_password = load_secret("DB_PASSWORD")
except ConfigurationError as exc:
    raise SystemExit(f"Invalid configuration: {exc}") from None

# Reveal the secret only at the boundary that needs it:
connect(host=settings.redis_host, password=db_password.reveal())
```

### Supported settings

| Environment variable | Field | Type | Default / Required | Validation |
| --- | --- | --- | --- | --- |
| `FREIGHT_ENV` | `freight_env` | `str` | `"development"` | One of `development`, `lab`, `test`, `loadtest`, `production` |
| `INFRA_CONSUL_URL` | `consul_url` | `str` | **Required** | `http`/`https` base URL, no credentials, dangling `:`, path (`""` or `"/"`; single trailing `/` normalized away), `?`, or `#`; port `1–65535` |
| `INFRA_RABBITMQ_HOST` | `rabbitmq_host` | `str` | **Required** | Hostname without scheme or port |
| `INFRA_REDIS_HOST` | `redis_host` | `str` | **Required** | Hostname without scheme or port |
| `INFRA_STUB_PORT` | `stub_port` | `int` | `8000` | Integer `1–65535`, must differ from `INFRA_STUB_INTERNAL_PORT` |
| `INFRA_STUB_INTERNAL_PORT` | `stub_internal_port` | `int` | `9000` | Integer `1–65535`, must differ from `INFRA_STUB_PORT` |
| `POLICY_CHECK_INTERVAL` | `check_interval` | `timedelta` | `2s` | Positive duration (`ms`, `s`, `m`, `h`) |
| `POLICY_CHECK_TIMEOUT` | `check_timeout` | `timedelta` | `500ms` | Positive duration, strictly shorter than `POLICY_CHECK_INTERVAL` |
| `POLICY_DEREGISTER_AFTER` | `deregister_after` | `timedelta` | `30s` | Positive duration, strictly greater than `POLICY_CHECK_INTERVAL` |
| `POLICY_CACHE_ENABLED` | `cache_enabled` | `bool` | `true` | Case-insensitive `true` or `false` (local platform option; not yet in `base.env`) |

Duration values use a positive integer (up to 9 digits) immediately followed by
`ms`, `s`, `m`, or `h` (for example `500ms`, `2s`, `5m`, `1h`). Zero, negative,
fractional, whitespace-padded, and unsupported units are rejected.

### Validation behavior

- Surrounding whitespace and empty strings are rejected for every setting.
- Missing required settings report `<KEY> is required`.
- Validation collects errors across all settings and raises a single
  `ConfigurationError` identifying each invalid key without exposing secret
  values.
- Cross-field rules enforce `INFRA_STUB_PORT != INFRA_STUB_INTERNAL_PORT`,
  `POLICY_CHECK_TIMEOUT < POLICY_CHECK_INTERVAL`, and
  `POLICY_DEREGISTER_AFTER > POLICY_CHECK_INTERVAL`.

### Secret files (`*_FILE`)

Use `load_secret(name, environ=None)` for secrets. It:

- Requires an uppercase key name without a `_FILE` suffix.
- Reads only from `{name}_FILE` (never falling back to plain `{name}`).
- Requires an absolute path (for example `/run/secrets/matching_password` in
  production or a `tmp_path` file in tests).
- Enforces a 64 KiB size limit, valid UTF-8, no NUL bytes, and nonempty content.
- Strips at most one trailing `\r\n` or `\n`, preserving internal newlines.
- Wraps the value in `Secret`, whose `repr()` and `str()` always return
  `Secret(<redacted>)`. Call `.reveal()` only where the secret is consumed.
- Raises `ConfigurationError` without secret contents or chained tracebacks.

### Configuration precedence

LLD §8.10 defines precedence from lowest to highest:

1. Code defaults (in `PlatformSettings.load()`).
2. `infra/config/base.env`.
3. Profile files (`lab.env`, `test.env`, `loadtest.env`).
4. Compose `environment:` overrides.
5. Secret files (`*_FILE` under `/run/secrets`).

Docker Compose resolves layers 2–4 into the container's effective environment
before Python starts. `freight_platform.config` intentionally does not parse
`.env` files itself: it layers code defaults beneath the effective environment
mapping (layers 1–4) and resolves secrets strictly from `*_FILE` (layer 5), so
a secret file always overrides any plain environment variable of the same name.

### Adding new fields safely

Add a field to `PlatformSettings` with an explicit type, parse it in
`PlatformSettings.load()` using the existing `_Reader` helpers (`text`, `port`,
`duration`, `host`, `url`, `boolean`), enforce any cross-field invariants
before raising `ConfigurationError`, and add unit tests covering valid values,
invalid boundaries, and error messages.

### Testing without mutating `os.environ`

```python
from freight_platform.config import PlatformSettings

settings = PlatformSettings.load(
    {
        "INFRA_CONSUL_URL": "http://consul:8500",
        "INFRA_RABBITMQ_HOST": "rabbitmq",
        "INFRA_REDIS_HOST": "redis",
        "FREIGHT_ENV": "test",
    }
)
```

For secrets, write a file under pytest's `tmp_path` fixture and pass
`{"MY_SECRET_FILE": str(path)}` to `load_secret("MY_SECRET", env)`.

## Readiness metadata and Consul registration (T26 Phase 2)

`make_ready_view()` and `health_urlpatterns()` accept optional keyword-only
`version`, `config_version`, and `instance` arguments. Omitting them preserves
the minimal T02 response body (`{"status": "ready"}` / `{"status": "not_ready"}`).
When supplied, `/ready` includes `VERSION`, `CONFIG_VERSION`, and `instance` on
both HTTP `200` and HTTP `503`. Build/runtime metadata (`VERSION`,
`CONFIG_VERSION`, and container hostname/instance ID) is supplied by each
service entrypoint rather than added to `PlatformSettings`.

`freight_platform.consul` builds and maintains the two Consul registrations per
instance using `PlatformSettings` (`check_interval`, `check_timeout`,
`deregister_after`, `stub_port`, `stub_internal_port`):

- Public service `<name>` (`ID`: `<name>-<instance>`, default port `8000`):
  includes `traefik.enable=true`,
  `traefik.http.services.<name>.loadbalancer.server.port=<port>`, and any
  deduplicated caller-supplied `public_tags` (for example `freight.lab-stub` on
  the T03 stub).
- Internal service `<name>-internal` (`ID`: `<name>-internal-<instance>`,
  default port `9000`): always registered with `Tags: []` (no Traefik tags).
- Both register an HTTP `GET /ready` check (default `2s` interval, `500ms`
  timeout, `30s` deregistration after critical).

`ConsulRegistrar` runs reconciliation in a background daemon thread so startup
is never blocked when Consul is down. It retries on failure, isolates
per-service registration and deregistration errors, and skips re-registering
unchanged services so passing checks are not reset. Drift detection covers
`Service`, `Address`, `Port`, and `Tags` returned by `/v1/agent/services`; it
does not inspect `/v1/agent/checks`, because consistent with LLD §8.10 (no hot
reload) health-check changes require container recreation.

## Listener separation and audience enforcement (T26 Phase 3)

`freight_platform.listeners` defines declarative listener contracts aligned
with Phase 2 Consul ports (`build_listener_specs(settings)`):

- Public listener (`port=8000`, audience `freight-api`): serves `/api/v1/...`,
  rejects `/internal` and `/internal/...` (and traversal/double-slash variants)
  with HTTP `404`.
- Internal listener (`port=9000`, audience `freight-internal`): serves
  `/internal/v1/...` only, returning HTTP `404` for public/unknown routes.
- `/health` and `/ready` remain unauthenticated probes on both listeners.
- `/_lab/...` routes are rejected unless `lab_enabled=True` on the public
  listener with `freight_env="lab"`, and still require valid `freight-api`
  bearer authentication (no auth bypass).
- Missing, malformed, invalid, or wrong-audience tokens return HTTP `401`.
- Valid `freight-internal` tokens whose role is not `SERVICE` or whose `sub` is
  not in `allowed_callers` return HTTP `403`.

`make_listener_middleware(guard, *, drain_gate=None)` enforces `guard` before
view dispatch and optionally integrates `RequestDrainGate`: non-probe requests
arriving after shutdown begins receive HTTP `503` without incrementing
in-flight counts, and admitted requests always call `exit()` in a `finally`
block.

Note: `freight_platform.listeners` enforces the boundary inside each listener
application; it does **not** bind TCP sockets itself. Service entrypoints and
Compose must run separate public (`8000`) and internal (`9000`) processes with
distinct `ListenerGuard` and `TokenVerifier` instances.

## SIGTERM lifecycle and graceful drain (T26 Phase 4)

`freight_platform.lifecycle` coordinates ordered, idempotent shutdown:

1. `begin_shutdown`: marks `ShutdownState` and closes `RequestDrainGate`.
2. `deregister`: calls `registrar.stop(deregister=True)`.
3. `ready_503`: `/ready` now returns HTTP `503`.
4. `pre_drain_wait`: waits `5.0s` (`DEFAULT_PRE_DRAIN_WAIT`).
5. `drain`: waits up to `30.0s` (`DEFAULT_DRAIN_TIMEOUT`) for in-flight
   requests to complete.
6. `complete`: returns `ShutdownReport`, including `registrar_stopped=False`
   when a registrar thread remained alive past its join timeout.

For multi-worker servers, use `SharedShutdownState(flag_path)` so all workers
in the same container observe shutdown immediately via an atomically written
flag file (`tempfile` + `fsync` + `os.replace()`). Each container replica must
use a private writable path (never a volume shared across replicas). Call
`clear_shutdown_flag(flag_path)` once during container startup before workers
start—never during normal request handling or shutdown.

`build_role_lifecycle(role, ...)` supports `web`, `outbox`, `consumer`, and
`timers`. Non-`web` roles never attach a web Consul registrar or HTTP drain
gate. Keep migrations as one-shot jobs and scale `timers` independently of
`web`. Compose should set `stop_grace_period >= 35s` to cover the 5 s pre-drain
wait plus 30 s drain.
