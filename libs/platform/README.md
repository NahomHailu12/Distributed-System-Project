# Freight platform foundation

This package supplies the T02 PR 1 error, correlation, JSON logging and health
utilities. It targets Python 3.12. Install it from this directory with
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
from rest_framework.views import APIView
from rest_framework.response import Response
from freight_platform.audit import audit_action, audited, set_audit_resource
from freight_platform.idempotency import idempotent

@audit_action("LOAD_CREATE", "load")
class CreateLoad(APIView):
    @idempotent
    @audited
    def post(self, request):
        # Create the load using the same database transaction.
        load = create_load(request.data, request.user)
        set_audit_resource(request, load.id)
        return Response({"id": str(load.id)}, status=201)
```

For an existing resource, pass `resource_kwarg="load_id"` to
`audit_action`. Use `set_audit_resource` for a newly created UUID and, when
needed, a verified `on_behalf_of` UUID. Audit detail accepts only this explicit
identifier. It never copies request bodies, query strings or authorization
headers. The authenticated principal must expose a UUID `pk` and a
`role` from the LLD role set. Service principals with text client IDs need a
stable UUID mapping in the service's authentication adapter.

For a non-idempotent endpoint such as token issuance, use `audited` without
`idempotent`. Never cache token responses. For a flow requiring a remote
preflight outside the transaction, call `execute_idempotent(request,
operation, using=...)` after the preflight. The operation must return a DRF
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

Install the `drf` and `test` extras with `python -m pip install -e ".[drf,test]"`
from `libs/platform`. Set `FREIGHT_TEST_POSTGRES_DSN` to a disposable PostgreSQL database with
permission to create schemas, then run
`python -m pytest -q libs/platform/tests`. The integration tests create and
drop a uniquely named schema. Without the variable, those tests are skipped.
