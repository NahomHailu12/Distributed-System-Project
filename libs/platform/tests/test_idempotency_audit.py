"""PostgreSQL integration tests for LLD 2.5 and 3.

Set FREIGHT_TEST_POSTGRES_DSN to a disposable PostgreSQL database. Each run
creates and drops its own schema. No production tables are touched.
"""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from freight_platform.idempotency import request_body_digest

ALIAS = "platform_test"
ACTOR = UUID("00000000-0000-4000-8000-000000000001")
OTHER = UUID("00000000-0000-4000-8000-000000000002")
RESOURCE = UUID("00000000-0000-4000-8000-000000000003")


def test_canonical_body_hash():
    assert request_body_digest({"a": 1, "b": [2]}) == request_body_digest({"b": [2], "a": 1})
    assert request_body_digest({"a": 1}) != request_body_digest({"a": 2})
    with pytest.raises(ValueError):
        request_body_digest({"a": float("nan")})


def test_replayed_error_uses_current_correlation_id(django_app_for_review, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from django.test import RequestFactory
    from freight_platform import idempotency
    from freight_platform.correlation import CorrelationMiddleware
    from freight_platform.errors import PlatformError
    from rest_framework.response import Response

    stored = {}
    calls = []
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor

    def fetch():
        if not calls:
            return "example-key"
        if not stored.get("read"):
            stored["read"] = True
            return None
        return (idempotency.request_body_digest({}), "POST", "/loads", 409, stored["body"])

    cursor.fetchone.side_effect = fetch
    connection = MagicMock()
    connection.cursor.return_value = cursor
    monkeypatch.setattr(idempotency, "connections", {"default": connection})
    monkeypatch.setattr(idempotency.transaction, "atomic", lambda **kwargs: nullcontext())
    monkeypatch.setattr(idempotency.transaction, "set_rollback", lambda *args, **kwargs: None)

    def operation():
        calls.append(True)
        body = PlatformError("CONFLICT", "Already changed", 409).as_dict()
        stored["body"] = body
        return Response(body, status=409)

    def handle(request):
        request.user = SimpleNamespace(pk=ACTOR, role="SHIPPER", is_authenticated=True)
        request.data = {}
        return idempotency.execute_idempotent(request, operation, authorize=lambda _: True)

    middleware = CorrelationMiddleware(handle)
    factory = RequestFactory()
    responses = [
        middleware(
            factory.post(
                "/loads",
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="example-key",
                HTTP_X_CORRELATION_ID=correlation,
            )
        )
        for correlation in ("original", "retry")
    ]
    first, replay = responses
    assert first.status_code == replay.status_code == 409
    assert first["X-Correlation-Id"] == first.data["correlationId"] == "original"
    assert replay["X-Correlation-Id"] == replay.data["correlationId"] == "retry"
    assert replay.data == {**first.data, "correlationId": "retry"}
    assert calls == [True]


def test_replay_requires_current_object_access(clean_pg):
    from freight_platform.idempotency import execute_idempotent

    request = make_request()
    access = [True]

    def authorize(_):
        return access[0]

    assert (
        execute_idempotent(
            request, lambda: effect(request, clean_pg), using=clean_pg, authorize=authorize
        ).status_code
        == 201
    )
    access[0] = False
    assert (
        execute_idempotent(
            request, lambda: pytest.fail("must not execute"), using=clean_pg, authorize=authorize
        ).status_code
        == 403
    )
    assert (
        execute_idempotent(
            request, lambda: pytest.fail("must not execute"), using=clean_pg
        ).status_code
        == 403
    )
    assert count(clean_pg, "effects") == 1


@pytest.fixture(scope="module")
def pg():
    dsn = os.getenv("FREIGHT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set FREIGHT_TEST_POSTGRES_DSN for PostgreSQL integration tests")
    import django
    import psycopg2
    from django.apps import apps
    from django.conf import settings
    from django.db import connections
    from psycopg2.extensions import parse_dsn

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-only",
            ALLOWED_HOSTS=["testserver"],
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        )
    if not apps.ready:
        django.setup()
    schema = "platform_test_" + uuid4().hex
    params = parse_dsn(dsn)
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(f'CREATE SCHEMA "{schema}"')
    config = connections.databases["default"].copy()
    config.update(
        ENGINE="django.db.backends.postgresql",
        NAME=params.get("dbname", "postgres"),
        USER=params.get("user", ""),
        PASSWORD=params.get("password", ""),
        HOST=params.get("host", ""),
        PORT=params.get("port", ""),
        OPTIONS={"options": f"-c search_path={schema}"},
    )
    connections.databases[ALIAS] = config
    try:
        with connections[ALIAS].cursor() as cursor:
            cursor.execute("""
                CREATE TABLE idempotency_keys (
                    actor_id uuid NOT NULL, key text NOT NULL,
                    request_method text, request_path text, request_sha text NOT NULL,
                    status_code integer, response jsonb,
                    resource_id text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (actor_id, key)
                );
                CREATE TABLE outbox (
                    id bigserial PRIMARY KEY, event_id uuid NOT NULL UNIQUE,
                    exchange text NOT NULL, routing_key text NOT NULL,
                    payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
                    sent_at timestamptz, attempts integer NOT NULL DEFAULT 0
                );
                CREATE INDEX outbox_pending_idx ON outbox (id) WHERE sent_at IS NULL;
                CREATE TABLE audit_log (
                    id bigserial PRIMARY KEY, occurred_at timestamptz NOT NULL,
                    actor_id uuid, actor_role text, action text NOT NULL,
                    resource_type text, resource_id text, outcome text NOT NULL,
                    http_status integer, correlation_id text, detail jsonb
                );
                CREATE INDEX ON audit_log (resource_type, resource_id);
                CREATE INDEX ON audit_log (occurred_at);
                CREATE TABLE effects (id bigserial PRIMARY KEY, actor_id uuid NOT NULL);
            """)
        yield ALIAS
    finally:
        connections[ALIAS].close()
        del connections[ALIAS]
        del connections.databases[ALIAS]
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.fixture
def clean_pg(pg):
    from django.db import connections

    with connections[pg].cursor() as cursor:
        cursor.execute("TRUNCATE effects, audit_log, idempotency_keys RESTART IDENTITY")
    return pg


def make_request(actor=ACTOR, key="example-key", body=None, path="/loads"):
    from rest_framework.parsers import JSONParser
    from rest_framework.request import Request
    from rest_framework.test import APIRequestFactory

    raw = APIRequestFactory().post(
        path, {} if body is None else body, format="json", HTTP_IDEMPOTENCY_KEY=key
    )
    raw.correlation_id = "test-correlation"
    request = Request(raw, parsers=[JSONParser()], authenticators=[])
    request.user = SimpleNamespace(pk=actor, role="SHIPPER", is_authenticated=True)
    return request


def effect(request, using):
    from django.db import connections
    from freight_platform.audit import audit_success, set_audit_resource
    from rest_framework.response import Response

    with connections[using].cursor() as cursor:
        cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(request.user.pk)])
    set_audit_resource(request, RESOURCE)
    audit_success(request, 201, using=using, spec=("LOAD_CREATE", "load", None))
    return Response({"id": str(RESOURCE)}, status=201)


def count(using, table):
    from django.db import connections

    with connections[using].cursor() as cursor:
        cursor.execute(f"SELECT count(*) FROM {table}")
        return cursor.fetchone()[0]


def test_twenty_concurrent_duplicates_have_one_effect(clean_pg):
    from django.db import connections
    from freight_platform.idempotency import execute_idempotent

    barrier = Barrier(20)

    def send(_):
        try:
            request = make_request(body={"weight": 10})
            barrier.wait(timeout=20)
            response = execute_idempotent(
                request,
                lambda: effect(request, clean_pg),
                using=clean_pg,
                authorize=lambda request: None,
            )
            return response.status_code, response.data
        finally:
            connections[clean_pg].close()

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(send, range(20)))
    assert all(result == (201, {"id": str(RESOURCE)}) for result in results)
    assert count(clean_pg, "effects") == count(clean_pg, "idempotency_keys") == 1
    assert count(clean_pg, "audit_log") == 1


def test_mismatch_actor_isolation_and_path(clean_pg):
    from freight_platform.idempotency import execute_idempotent

    def send(actor, body, path="/loads"):
        request = make_request(actor=actor, body=body, path=path)
        return execute_idempotent(
            request,
            lambda: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        )

    assert send(ACTOR, {"a": 1, "b": 2}).status_code == 201
    assert send(ACTOR, {"b": 2, "a": 1}).status_code == 201
    assert send(ACTOR, {"a": 2}).status_code == 422
    assert send(ACTOR, {"a": 1, "b": 2}, "/other").status_code == 422
    assert send(OTHER, {"a": 2}).status_code == 201
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 2


def test_concurrent_different_bodies_have_one_winner(clean_pg):
    from django.db import connections
    from freight_platform.idempotency import execute_idempotent

    barrier = Barrier(2)

    def send(value):
        try:
            request = make_request(body={"value": value})
            barrier.wait(timeout=20)
            return execute_idempotent(
                request,
                lambda: effect(request, clean_pg),
                using=clean_pg,
                authorize=lambda request: None,
            ).status_code
        finally:
            connections[clean_pg].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [1, 2])) == [201, 422]
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 1


@pytest.mark.parametrize("key", ["x" * 8, "x" * 64])
def test_key_length_boundaries(clean_pg, key):
    from freight_platform.idempotency import execute_idempotent

    request = make_request(key=key)
    assert (
        execute_idempotent(
            request,
            lambda: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        ).status_code
        == 201
    )


@pytest.mark.parametrize("key", ["", "short", "x" * 65, "bad\nkey!"])
def test_invalid_key_does_not_execute(clean_pg, key):
    from freight_platform.idempotency import execute_idempotent

    request = make_request(key=key)
    response = execute_idempotent(
        request, lambda: effect(request, clean_pg), using=clean_pg, authorize=lambda request: None
    )
    assert response.status_code == 400
    assert count(clean_pg, "effects") == count(clean_pg, "idempotency_keys") == 0


def test_missing_actor_never_executes(clean_pg):
    from freight_platform.idempotency import execute_idempotent

    request = make_request(actor=None)
    response = execute_idempotent(
        request,
        lambda: pytest.fail("must not execute"),
        using=clean_pg,
        authorize=lambda request: None,
    )
    assert response.status_code == 401
    assert count(clean_pg, "idempotency_keys") == 0


def test_non_json_body_is_rejected(clean_pg):
    from freight_platform.idempotency import execute_idempotent

    request = make_request()
    request._request.META["CONTENT_TYPE"] = "text/plain"
    response = execute_idempotent(
        request,
        lambda: pytest.fail("must not execute"),
        using=clean_pg,
        authorize=lambda request: None,
    )
    assert response.status_code == 415


def test_exception_and_server_failure_roll_back_and_allow_retry(clean_pg):
    from freight_platform.idempotency import execute_idempotent
    from rest_framework.response import Response

    request = make_request()

    def fail():
        effect(request, clean_pg)
        raise RuntimeError("failure")

    with pytest.raises(RuntimeError, match="failure"):
        execute_idempotent(request, fail, using=clean_pg, authorize=lambda request: None)
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 0

    def unavailable():
        effect(request, clean_pg)
        return Response({"error": "unavailable"}, status=503)

    assert (
        execute_idempotent(
            request, unavailable, using=clean_pg, authorize=lambda request: None
        ).status_code
        == 503
    )
    assert count(clean_pg, "idempotency_keys") == count(clean_pg, "effects") == 0
    assert (
        execute_idempotent(
            request,
            lambda: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        ).status_code
        == 201
    )


def test_failed_response_rolls_back_effect_and_replays(clean_pg):
    from freight_platform.idempotency import execute_idempotent
    from rest_framework.response import Response

    request = make_request()

    def conflict():
        effect(request, clean_pg)
        return Response({"error": "conflict"}, status=409)

    first = execute_idempotent(request, conflict, using=clean_pg, authorize=lambda request: None)
    replay = execute_idempotent(
        request, lambda: pytest.fail("must replay"), using=clean_pg, authorize=lambda request: None
    )
    assert (
        (first.status_code, first.data)
        == (replay.status_code, replay.data)
        == (409, {"error": "conflict"})
    )
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 0


def test_platform_error_replays_without_business_writes(clean_pg):
    from freight_platform.errors import PlatformError
    from freight_platform.idempotency import execute_idempotent

    request = make_request()

    def conflict():
        effect(request, clean_pg)
        raise PlatformError("ALREADY_AWARDED", "Load already awarded", 409)

    first = execute_idempotent(request, conflict, using=clean_pg, authorize=lambda request: None)
    replay = execute_idempotent(
        request, lambda: pytest.fail("must replay"), using=clean_pg, authorize=lambda request: None
    )
    assert first.status_code == replay.status_code == 409
    assert first.data == replay.data
    assert first.data["error"] == "ALREADY_AWARDED"
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 0
    assert count(clean_pg, "idempotency_keys") == 1


@pytest.mark.parametrize("kind", ["conflict", "validation", "not_found", "denied"])
def test_drf_errors_replay_without_business_writes(clean_pg, kind):
    from django.core.exceptions import PermissionDenied
    from django.http import Http404
    from freight_platform.idempotency import execute_idempotent
    from rest_framework.exceptions import APIException, ValidationError

    class Conflict(APIException):
        status_code = 409

    error, status = {
        "conflict": (Conflict("conflict"), 409),
        "validation": (ValidationError("invalid"), 400),
        "not_found": (Http404(), 404),
        "denied": (PermissionDenied(), 403),
    }[kind]
    request = make_request()

    def fail():
        effect(request, clean_pg)
        raise error

    first = execute_idempotent(request, fail, using=clean_pg, authorize=lambda request: None)
    replay = execute_idempotent(
        request, lambda: pytest.fail("must replay"), using=clean_pg, authorize=lambda request: None
    )
    assert first.status_code == replay.status_code == status
    assert first.data == replay.data
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 0
    assert count(clean_pg, "idempotency_keys") == 1


def test_drf_error_does_not_poison_outer_atomic_request(clean_pg, monkeypatch):
    from django.db import connections, transaction
    from freight_platform.idempotency import execute_idempotent
    from rest_framework.exceptions import ValidationError

    monkeypatch.setitem(connections[clean_pg].settings_dict, "ATOMIC_REQUESTS", True)
    request = make_request()

    def fail():
        raise ValidationError("invalid")

    with transaction.atomic(using=clean_pg):
        response = execute_idempotent(request, fail, using=clean_pg, authorize=lambda request: None)
        assert response.status_code == 400
        assert not transaction.get_rollback(using=clean_pg)
    assert count(clean_pg, "idempotency_keys") == 1


def test_outer_rollback_removes_effect_key_and_audit(clean_pg):
    from django.db import transaction
    from freight_platform.idempotency import execute_idempotent

    request = make_request()
    with transaction.atomic(using=clean_pg):
        execute_idempotent(
            request,
            lambda: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        )
        transaction.set_rollback(True, using=clean_pg)
    assert count(clean_pg, "effects") == count(clean_pg, "audit_log") == 0
    assert count(clean_pg, "idempotency_keys") == 0
    assert (
        execute_idempotent(
            request,
            lambda: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        ).status_code
        == 201
    )


def test_purge_only_removes_old_keys(clean_pg):
    from django.db import connections
    from freight_platform.idempotency import execute_idempotent, purge_expired_idempotency

    for key in ("old-key-1", "new-key-1"):
        request = make_request(key=key)
        execute_idempotent(
            request,
            lambda request=request: effect(request, clean_pg),
            using=clean_pg,
            authorize=lambda request: None,
        )
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "UPDATE idempotency_keys SET created_at = now() - interval '25 hours' WHERE key = %s",
            ["old-key-1"],
        )
    assert purge_expired_idempotency(using=clean_pg) == 1
    assert count(clean_pg, "idempotency_keys") == 1


@pytest.fixture
def audit_client(clean_pg):
    from django.test import Client, override_settings
    from django.urls import path
    from freight_platform.audit import audit_action, audited, set_audit_resource
    from freight_platform.idempotency import idempotent
    from rest_framework.authentication import BaseAuthentication
    from rest_framework.exceptions import APIException, AuthenticationFailed, PermissionDenied
    from rest_framework.response import Response
    from rest_framework.views import APIView

    class TestAuthentication(BaseAuthentication):
        def authenticate(self, request):
            if request.headers.get("X-Test-Anonymous"):
                raise AuthenticationFailed()
            return SimpleNamespace(pk=ACTOR, role="SHIPPER", is_authenticated=True), None

        def authenticate_header(self, request):
            return "Test"

    class Conflict(APIException):
        status_code = 409

    @audit_action("LOAD_CREATE", "load", resource_kwarg="load_id")
    class TestView(APIView):
        authentication_classes = [TestAuthentication]
        permission_classes = []

        @idempotent(using=clean_pg, authorize=lambda request, **kwargs: None)
        @audited(using=clean_pg)
        def post(self, request, load_id):
            if request.data.get("deny"):
                raise PermissionDenied()
            if request.data.get("fail"):
                raise RuntimeError("internal failure")
            if request.data.get("conflict"):
                from django.db import connections

                with connections[clean_pg].cursor() as cursor:
                    cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(ACTOR)])
                raise Conflict()
            set_audit_resource(request, load_id, on_behalf_of=OTHER)
            from django.db import connections

            with connections[clean_pg].cursor() as cursor:
                cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(ACTOR)])
            return Response({"id": str(load_id)}, status=201)

    module = sys.modules[__name__]
    module.urlpatterns = [path("loads/<uuid:load_id>", TestView.as_view())]
    with override_settings(
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["testserver"],
        MIDDLEWARE=[
            "freight_platform.correlation.CorrelationMiddleware",
            "freight_platform.audit.AuditMiddleware",
        ],
        FREIGHT_AUDIT_DATABASE_ALIAS=clean_pg,
        REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
    ):
        yield Client(raise_request_exception=False)
    del module.urlpatterns


def test_audit_schema_and_no_sensitive_data(audit_client, clean_pg):
    from django.db import connections

    url = f"/loads/{RESOURCE}"
    headers = {"HTTP_IDEMPOTENCY_KEY": "example-key", "HTTP_X_CORRELATION_ID": "test-correlation"}
    response = audit_client.post(
        url, {"password": "secret-password"}, content_type="application/json", **headers
    )
    assert response.status_code == 201
    replay = audit_client.post(
        url,
        {"password": "secret-password"},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="example-key",
        HTTP_X_CORRELATION_ID="replay-correlation",
    )
    assert replay.status_code == 201
    denied = audit_client.post(
        url,
        {"deny": True, "token": "secret-token"},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="denied-key",
        HTTP_X_CORRELATION_ID="denied-correlation",
    )
    assert denied.status_code == 403
    failed = audit_client.post(
        url, {"fail": True}, content_type="application/json", HTTP_IDEMPOTENCY_KEY="failure-key"
    )
    assert failed.status_code == 500
    conflict = audit_client.post(
        url,
        {"conflict": True},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="conflict-key",
    )
    assert conflict.status_code == 409
    anonymous = audit_client.post(
        url, {}, content_type="application/json", HTTP_X_TEST_ANONYMOUS="1"
    )
    assert anonymous.status_code == 401
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT occurred_at, actor_id, actor_role, action, resource_type, resource_id, "
            "outcome, http_status, correlation_id, detail FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert len(rows) == 6
    success, replay_row, denied_row, failed_row, conflict_row, anonymous_row = rows
    assert success[0] is not None
    assert str(success[1]) == str(ACTOR)
    assert success[2:5] == ("SHIPPER", "LOAD_CREATE", "load")
    assert success[5:9] == (str(RESOURCE), "SUCCESS", 201, "test-correlation")
    detail = json.loads(success[9]) if isinstance(success[9], str) else success[9]
    assert detail == {"onBehalfOf": str(OTHER)}
    assert replay_row[5:9] == (str(RESOURCE), "REPLAY", 201, "replay-correlation")
    replay_detail = json.loads(replay_row[9]) if isinstance(replay_row[9], str) else replay_row[9]
    assert replay_detail == {}
    assert denied_row[6:9] == ("DENIED", 403, "denied-correlation")
    assert failed_row[6:8] == ("FAILED", 500)
    assert conflict_row[6:8] == ("FAILED", 409)
    assert anonymous_row[1:3] == (None, None)
    assert anonymous_row[6:8] == ("DENIED", 401)
    assert "secret-password" not in str(rows) and "secret-token" not in str(rows)
    assert count(clean_pg, "effects") == 1


def test_replay_revoked_during_postgres_conflict(clean_pg):
    from threading import Event
    from time import monotonic, sleep

    from django.db import connections
    from freight_platform.idempotency import execute_idempotent
    from test_idempotency_audit import count, effect, make_request

    entered, release, checked = Event(), Event(), Event()
    allowed = [True]
    pid = []

    def first():
        try:
            request = make_request()

            def operation():
                result = effect(request, clean_pg)
                entered.set()
                assert release.wait(20)
                return result

            return execute_idempotent(request, operation, using=clean_pg).status_code
        finally:
            connections[clean_pg].close()

    def duplicate():
        try:
            with connections[clean_pg].cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid.append(cursor.fetchone()[0])

            def authorize(_):
                result = allowed[0]
                checked.set()
                return result

            return execute_idempotent(
                make_request(),
                lambda: pytest.fail("duplicate effect"),
                using=clean_pg,
                authorize=authorize,
            ).status_code
        finally:
            connections[clean_pg].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(first)
        try:
            assert entered.wait(10)
            loser = pool.submit(duplicate)
            assert checked.wait(10)
            deadline = monotonic() + 10
            while True:
                with connections[clean_pg].cursor() as cursor:
                    cursor.execute("SELECT cardinality(pg_blocking_pids(%s))", [pid[0]])
                    if cursor.fetchone()[0]:
                        break
                assert monotonic() < deadline, "duplicate never blocked on the unique key"
                sleep(0.02)
            allowed[0] = False
        finally:
            release.set()
        assert winner.result(timeout=10) == 201
        assert loser.result(timeout=10) == 403
    assert count(clean_pg, "effects") == 1


def test_replay_audit_failure_returns_503_and_retry_records_replay(
    audit_client, clean_pg, monkeypatch
):
    from django.db import OperationalError, connections
    from freight_platform import idempotency

    url = f"/loads/{RESOURCE}"
    first = audit_client.post(
        url,
        {"x": 1},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="retry-replay-key",
        HTTP_X_CORRELATION_ID="corr-first",
    )
    assert first.status_code == 201

    def fail_insert(*args, **kwargs):
        raise OperationalError("simulated replay audit failure")

    real_replay = idempotency.audit_replay
    monkeypatch.setattr(idempotency, "audit_replay", fail_insert)
    failed = audit_client.post(
        url,
        {"x": 1},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="retry-replay-key",
        HTTP_X_CORRELATION_ID="corr-fail",
    )
    assert failed.status_code == 503
    assert failed.json()["error"] == "AUDIT_UNAVAILABLE"
    assert count(clean_pg, "effects") == 1

    # Restore and retry with same key: must succeed and write REPLAY row.
    monkeypatch.setattr(idempotency, "audit_replay", real_replay)
    retried = audit_client.post(
        url,
        {"x": 1},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="retry-replay-key",
        HTTP_X_CORRELATION_ID="corr-retry",
    )
    assert retried.status_code == 201
    assert retried.json() == first.json()
    assert count(clean_pg, "effects") == 1
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status, correlation_id, resource_id, detail "
            "FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert len(rows) == 3
    assert rows[0][0:4] == ("SUCCESS", 201, "corr-first", str(RESOURCE))
    assert rows[1][0:4] == ("FAILED", 503, "corr-fail", str(RESOURCE))
    assert rows[2][0:4] == ("REPLAY", 201, "corr-retry", str(RESOURCE))
    replay_detail = json.loads(rows[2][4]) if isinstance(rows[2][4], str) else rows[2][4]
    assert replay_detail == {}


def test_replay_runs_outside_lookup_transaction_and_handles_commit_failure(clean_pg, monkeypatch):
    from django.db import OperationalError, connections, transaction
    from freight_platform.audit import audit_replay
    from freight_platform.idempotency import execute_idempotent

    request = make_request()
    request._request._platform_audit_spec = ("LOAD_CREATE", "load", None)
    request._platform_audit_resource = str(RESOURCE)
    first = execute_idempotent(
        request, lambda: effect(request, clean_pg), using=clean_pg, authorize=lambda _: True
    )
    assert first.status_code == 201

    observed_in_atomic = []
    real_atomic = transaction.atomic
    commit_fail = [True]

    class _ReplayAtomic:
        def __init__(self, using):
            self._inner = real_atomic(using=using)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, exc_type, exc_val, exc_tb):
            if observed_in_atomic and commit_fail[0]:
                self._inner.__exit__(OperationalError, OperationalError("commit failed"), None)
                raise OperationalError("commit failed")
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

    def spy_replay(req, status, resource_id, *, using="default", spec=None):
        observed_in_atomic.append(connections[using].in_atomic_block)
        assert (
            not connections[using].in_atomic_block or len(connections[using].savepoint_ids) == 0
        ), "REPLAY audit must run in a top-level transaction, not a savepoint"
        return audit_replay(req, status, resource_id, using=using, spec=spec)

    from freight_platform import idempotency

    monkeypatch.setattr(idempotency, "audit_replay", spy_replay)
    monkeypatch.setattr(
        idempotency.transaction, "atomic", lambda using="default": _ReplayAtomic(using)
    )

    replay_req = make_request()
    replay_req._request._platform_audit_spec = ("LOAD_CREATE", "load", None)
    replay_req._request.correlation_id = "corr-commit-fail"
    failed = execute_idempotent(
        replay_req,
        lambda: pytest.fail("must not re-execute"),
        using=clean_pg,
        authorize=lambda _: True,
    )
    assert failed.status_code == 503
    assert failed.data["error"] == "AUDIT_UNAVAILABLE"
    assert not getattr(replay_req._request, "_platform_audit_recorded", False)
    assert observed_in_atomic == [True]
    assert count(clean_pg, "effects") == 1
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT status_code, resource_id FROM idempotency_keys WHERE actor_id=%s AND key=%s",
            [str(ACTOR), "example-key"],
        )
        assert cursor.fetchone() == (201, str(RESOURCE))

    commit_fail[0] = False
    retry_req = make_request()
    retry_req._request._platform_audit_spec = ("LOAD_CREATE", "load", None)
    retry_req._request.correlation_id = "corr-commit-ok"
    retried = execute_idempotent(
        retry_req,
        lambda: pytest.fail("must not re-execute"),
        using=clean_pg,
        authorize=lambda _: True,
    )
    assert retried.status_code == 201
    assert retried.data == first.data
    assert count(clean_pg, "effects") == 1
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status, correlation_id, resource_id FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert rows == [
        ("SUCCESS", 201, "test-correlation", str(RESOURCE)),
        ("REPLAY", 201, "corr-commit-ok", str(RESOURCE)),
    ]


def test_missing_idempotency_key_and_unmatched_post_audit_rules(audit_client, clean_pg):
    from django.db import connections

    url = f"/loads/{RESOURCE}"
    missing = audit_client.post(
        url, {"x": 1}, content_type="application/json", HTTP_X_CORRELATION_ID="corr-no-key"
    )
    assert missing.status_code == 400
    short = audit_client.post(
        url,
        {"x": 1},
        content_type="application/json",
        HTTP_IDEMPOTENCY_KEY="bad",
        HTTP_X_CORRELATION_ID="corr-short-key",
    )
    assert short.status_code == 400
    unmatched = audit_client.post("/unmatched/route", {}, content_type="application/json")
    assert unmatched.status_code == 404

    with connections[clean_pg].cursor() as cursor:
        cursor.execute("SELECT outcome, http_status, correlation_id FROM audit_log ORDER BY id")
        rows = cursor.fetchall()
    assert rows == [
        ("FAILED", 400, "corr-no-key"),
        ("FAILED", 400, "corr-short-key"),
    ]


def test_mixed_hundred_write_requests_produce_exact_hundred_audit_rows(audit_client, clean_pg):
    from django.db import connections

    url = f"/loads/{RESOURCE}"
    expected = {"SUCCESS": 0, "REPLAY": 0, "DENIED": 0, "FAILED": 0}
    for i in range(40):
        res = audit_client.post(
            url,
            {"n": i},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"mix-key-{i:04d}",
            HTTP_X_CORRELATION_ID=f"corr-ok-{i}",
        )
        assert res.status_code == 201
        expected["SUCCESS"] += 1
    for i in range(20):
        res = audit_client.post(
            url,
            {"n": i},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"mix-key-{i:04d}",
            HTTP_X_CORRELATION_ID=f"corr-replay-{i}",
        )
        assert res.status_code == 201
        expected["REPLAY"] += 1
    for i in range(10):
        res = audit_client.post(
            url,
            {"deny": True},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"mix-deny-{i:04d}",
        )
        assert res.status_code == 403
        expected["DENIED"] += 1
    for _ in range(10):
        res = audit_client.post(url, {}, content_type="application/json", HTTP_X_TEST_ANONYMOUS="1")
        assert res.status_code == 401
        expected["DENIED"] += 1
    for i in range(10):
        res = audit_client.post(url, {"n": i}, content_type="application/json")
        assert res.status_code == 400
        expected["FAILED"] += 1
    for i in range(5):
        res = audit_client.post(
            url,
            {"conflict": True},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"mix-conf-{i:04d}",
        )
        assert res.status_code == 409
        expected["FAILED"] += 1
    for i in range(5):
        res = audit_client.post(
            url,
            {"fail": True},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"mix-fail-{i:04d}",
        )
        assert res.status_code == 500
        expected["FAILED"] += 1

    assert sum(expected.values()) == 100
    assert count(clean_pg, "effects") == 40
    assert count(clean_pg, "outbox") == 0
    with connections[clean_pg].cursor() as cursor:
        cursor.execute("SELECT outcome, count(*) FROM audit_log GROUP BY outcome")
        actual = dict(cursor.fetchall())
    assert sum(actual.values()) == 100
    assert actual == expected


def test_replay_204_null_preserves_resource_id_and_outbox(clean_pg):
    from django.db import connections
    from django.test import Client, override_settings
    from django.urls import path
    from freight_platform.audit import audit_action, audited, set_audit_resource
    from freight_platform.idempotency import idempotent
    from rest_framework.authentication import BaseAuthentication
    from rest_framework.response import Response
    from rest_framework.views import APIView

    session_id = uuid4()
    executions = [0]

    class TestAuth(BaseAuthentication):
        def authenticate(self, request):
            return SimpleNamespace(pk=ACTOR, role="SHIPPER", is_authenticated=True), None

        def authenticate_header(self, request):
            return "Test"

    @audit_action("AUTH_LOGOUT", "session")
    class NoContentView(APIView):
        authentication_classes = [TestAuth]
        permission_classes = []

        @idempotent(using=clean_pg, authorize=lambda request, **kwargs: True)
        @audited(using=clean_pg)
        def post(self, request):
            executions[0] += 1
            set_audit_resource(request, session_id)
            with connections[clean_pg].cursor() as cursor:
                cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(ACTOR)])
                cursor.execute(
                    "INSERT INTO outbox (event_id, exchange, routing_key, payload, created_at, "
                    "attempts) VALUES (%s, 'ex', 'rk', '{}'::jsonb, now(), 0)",
                    [str(uuid4())],
                )
            return Response(status=204)

    module = sys.modules[__name__]
    old_patterns = getattr(module, "urlpatterns", None)
    module.urlpatterns = [path("logout", NoContentView.as_view())]
    try:
        with override_settings(
            ROOT_URLCONF=__name__,
            ALLOWED_HOSTS=["testserver"],
            MIDDLEWARE=[
                "freight_platform.correlation.CorrelationMiddleware",
                "freight_platform.audit.AuditMiddleware",
            ],
            FREIGHT_AUDIT_DATABASE_ALIAS=clean_pg,
            REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
        ):
            client = Client(raise_request_exception=False)
            first = client.post(
                "/logout",
                {},
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="logout-204-key",
                HTTP_X_CORRELATION_ID="corr-204-first",
            )
            assert first.status_code == 204
            assert count(clean_pg, "outbox") == 1
            replay = client.post(
                "/logout",
                {},
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="logout-204-key",
                HTTP_X_CORRELATION_ID="corr-204-replay",
            )
            assert replay.status_code == 204
    finally:
        if old_patterns is None:
            del module.urlpatterns
        else:
            module.urlpatterns = old_patterns

    assert executions[0] == 1
    assert count(clean_pg, "effects") == 1
    assert count(clean_pg, "outbox") == 1
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status, correlation_id, resource_id, detail "
            "FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert rows == [
        ("SUCCESS", 204, "corr-204-first", str(session_id), {}),
        ("REPLAY", 204, "corr-204-replay", str(session_id), {}),
    ] or rows == [
        ("SUCCESS", 204, "corr-204-first", str(session_id), "{}"),
        ("REPLAY", 204, "corr-204-replay", str(session_id), "{}"),
    ]


def test_business_commit_failure_rolls_back_success_and_records_failed(clean_pg, monkeypatch):
    from django.db import OperationalError, connections, transaction
    from django.test import Client, override_settings
    from django.urls import path
    from freight_platform import audit as audit_mod
    from freight_platform.audit import audit_action, audited, set_audit_resource
    from rest_framework.authentication import BaseAuthentication
    from rest_framework.response import Response
    from rest_framework.views import APIView

    class TestAuth(BaseAuthentication):
        def authenticate(self, request):
            return SimpleNamespace(pk=ACTOR, role="SHIPPER", is_authenticated=True), None

        def authenticate_header(self, request):
            return "Test"

    @audit_action("LOAD_CREATE", "load")
    class CommitFailView(APIView):
        authentication_classes = [TestAuth]
        permission_classes = []

        @audited(using=clean_pg)
        def post(self, request):
            set_audit_resource(request, RESOURCE)
            with connections[clean_pg].cursor() as cursor:
                cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(ACTOR)])
            return Response({"id": str(RESOURCE)}, status=201)

    real_atomic = transaction.atomic
    armed = [True]

    class _CommitFailAtomic:
        def __init__(self, using):
            self._inner = real_atomic(using=using)

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, exc_type, exc_val, exc_tb):
            if armed[0]:
                armed[0] = False
                self._inner.__exit__(OperationalError, OperationalError("commit failed"), None)
                raise OperationalError("commit failed")
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

    monkeypatch.setattr(
        audit_mod.transaction, "atomic", lambda using="default": _CommitFailAtomic(using)
    )

    module = sys.modules[__name__]
    old_patterns = getattr(module, "urlpatterns", None)
    module.urlpatterns = [path("commit-fail", CommitFailView.as_view())]
    try:
        with override_settings(
            ROOT_URLCONF=__name__,
            ALLOWED_HOSTS=["testserver"],
            MIDDLEWARE=[
                "freight_platform.correlation.CorrelationMiddleware",
                "freight_platform.audit.AuditMiddleware",
            ],
            FREIGHT_AUDIT_DATABASE_ALIAS=clean_pg,
            REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
        ):
            client = Client(raise_request_exception=False)
            res = client.post(
                "/commit-fail",
                {},
                content_type="application/json",
                HTTP_X_CORRELATION_ID="corr-biz-commit-fail",
            )
    finally:
        if old_patterns is None:
            del module.urlpatterns
        else:
            module.urlpatterns = old_patterns

    assert res.status_code == 500
    assert count(clean_pg, "effects") == 0
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status, correlation_id, resource_id FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert rows == [("FAILED", 500, "corr-biz-commit-fail", str(RESOURCE))]


def test_replay_failure_without_url_kwarg_preserves_resource_id(clean_pg, monkeypatch):
    from django.db import OperationalError, connections
    from django.test import Client, override_settings
    from django.urls import path
    from freight_platform import idempotency
    from freight_platform.audit import audit_action, audited, set_audit_resource
    from freight_platform.idempotency import idempotent
    from rest_framework.authentication import BaseAuthentication
    from rest_framework.response import Response
    from rest_framework.views import APIView

    class TestAuth(BaseAuthentication):
        def authenticate(self, request):
            return SimpleNamespace(pk=ACTOR, role="SHIPPER", is_authenticated=True), None

        def authenticate_header(self, request):
            return "Test"

    @audit_action("LOAD_CREATE", "load")
    class CreateLoadView(APIView):
        authentication_classes = [TestAuth]
        permission_classes = []

        @idempotent(using=clean_pg, authorize=lambda request, **kwargs: True)
        @audited(using=clean_pg)
        def post(self, request):
            set_audit_resource(request, RESOURCE)
            with connections[clean_pg].cursor() as cursor:
                cursor.execute("INSERT INTO effects (actor_id) VALUES (%s)", [str(ACTOR)])
            return Response({"id": str(RESOURCE)}, status=201)

    module = sys.modules[__name__]
    old_patterns = getattr(module, "urlpatterns", None)
    module.urlpatterns = [path("loads", CreateLoadView.as_view())]
    try:
        with override_settings(
            ROOT_URLCONF=__name__,
            ALLOWED_HOSTS=["testserver"],
            MIDDLEWARE=[
                "freight_platform.correlation.CorrelationMiddleware",
                "freight_platform.audit.AuditMiddleware",
            ],
            FREIGHT_AUDIT_DATABASE_ALIAS=clean_pg,
            REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
        ):
            client = Client(raise_request_exception=False)
            first = client.post(
                "/loads",
                {"origin": "Addis"},
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="no-kwarg-replay-key",
                HTTP_X_CORRELATION_ID="corr-no-kwarg-first",
            )
            assert first.status_code == 201

            real_replay = idempotency.audit_replay

            def fail_replay(*args, **kwargs):
                raise OperationalError("simulated replay audit failure")

            monkeypatch.setattr(idempotency, "audit_replay", fail_replay)
            failed = client.post(
                "/loads",
                {"origin": "Addis"},
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="no-kwarg-replay-key",
                HTTP_X_CORRELATION_ID="corr-no-kwarg-fail",
            )
            assert failed.status_code == 503
            assert failed.json()["error"] == "AUDIT_UNAVAILABLE"

            monkeypatch.setattr(idempotency, "audit_replay", real_replay)
            retried = client.post(
                "/loads",
                {"origin": "Addis"},
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="no-kwarg-replay-key",
                HTTP_X_CORRELATION_ID="corr-no-kwarg-retry",
            )
            assert retried.status_code == 201
            assert retried.json() == first.json()
    finally:
        if old_patterns is None:
            del module.urlpatterns
        else:
            module.urlpatterns = old_patterns

    assert count(clean_pg, "effects") == 1
    with connections[clean_pg].cursor() as cursor:
        cursor.execute(
            "SELECT outcome, http_status, correlation_id, resource_id FROM audit_log ORDER BY id"
        )
        rows = cursor.fetchall()
    assert rows == [
        ("SUCCESS", 201, "corr-no-kwarg-first", str(RESOURCE)),
        ("FAILED", 503, "corr-no-kwarg-fail", str(RESOURCE)),
        ("REPLAY", 201, "corr-no-kwarg-retry", str(RESOURCE)),
    ]
