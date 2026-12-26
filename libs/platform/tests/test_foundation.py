"""Tests for T02 PR 1 platform foundation."""

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http import HTTPStatus
from io import BytesIO, StringIO
from logging.handlers import QueueHandler
from queue import Queue
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import django
import pytest
from django.apps import apps
from django.conf import settings
from django.core.handlers.asgi import ASGIHandler
from django.core.handlers.wsgi import WSGIHandler
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.test import AsyncClient, Client, RequestFactory, override_settings
from django.urls import path
from freight_platform.correlation import (
    CorrelationMiddleware,
    correlation_headers,
    create_detached_task,
    get_correlation_id,
)
from freight_platform.errors import PlatformError, drf_exception_handler
from freight_platform.health import (
    ShutdownState,
    check_database,
    health,
    health_urlpatterns,
    make_ready_view,
)
from freight_platform.logging import JsonFormatter, log_client_call

shutdown = ShutdownState()


def example_view(request, load_id):
    request.caller = "shipper"
    return HttpResponse(get_correlation_id())


async def async_view(request):
    await asyncio.sleep(0.01)
    return HttpResponse(get_correlation_id())


urlpatterns = [
    *health_urlpatterns(shutdown, lambda: True),
    path("loads/<int:load_id>", example_view),
    path("async", async_view),
]


@pytest.fixture(scope="module", autouse=True)
def django_settings():
    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-only",
            ALLOWED_HOSTS=["testserver"],
            ROOT_URLCONF=__name__,
            MIDDLEWARE=["freight_platform.correlation.CorrelationMiddleware"],
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        )
    if not apps.ready:
        django.setup()
    with override_settings(
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["testserver"],
        MIDDLEWARE=["freight_platform.correlation.CorrelationMiddleware"],
    ):
        yield


def request_with_id(value=None):
    return SimpleNamespace(META={} if value is None else {"HTTP_X_CORRELATION_ID": value})


def test_error_envelope_and_django_response():
    def view(request):
        error = PlatformError("ALREADY_AWARDED", "load already awarded", 409)
        assert str(error) == "load already awarded"
        return error.to_json_response()

    response = CorrelationMiddleware(view)(request_with_id("existing-id"))
    body = json.loads(response.content)
    assert set(body) == {"timestamp", "status", "error", "correlationId", "message"}
    assert datetime.fromisoformat(body["timestamp"]).utcoffset() == timedelta(0)
    assert body | {"timestamp": "ignored"} == {
        "timestamp": "ignored",
        "status": 409,
        "error": "ALREADY_AWARDED",
        "correlationId": "existing-id",
        "message": "load already awarded",
    }
    assert response.status_code == 409
    assert response["X-Correlation-Id"] == "existing-id"
    assert get_correlation_id() is None


@pytest.mark.parametrize("code,status", [("bad_code", 400), ("BAD__CODE", 400), ("BAD", 200)])
def test_invalid_errors(code, status):
    with pytest.raises(ValueError):
        PlatformError(code, "message", status)


@pytest.mark.parametrize("supplied", [None, "", "bad\r\nheader", "x" * 129])
def test_missing_or_invalid_id_is_generated(supplied):
    def view(request):
        assert request.correlation_id == get_correlation_id()
        assert correlation_headers() == {"X-Correlation-Id": request.correlation_id}
        return HttpResponse()

    response = CorrelationMiddleware(view)(request_with_id(supplied))
    assert UUID(response["X-Correlation-Id"]).version == 4
    assert get_correlation_id() is None


def test_context_reset_on_exception():
    def fail(request):
        raise RuntimeError("failure")

    with pytest.raises(RuntimeError):
        CorrelationMiddleware(fail)(request_with_id("test-id"))
    assert get_correlation_id() is None


def test_concurrent_requests_are_isolated():
    barrier = Barrier(2)

    def view(request):
        barrier.wait(timeout=5)
        assert get_correlation_id() == request.correlation_id
        return HttpResponse(get_correlation_id())

    middleware = CorrelationMiddleware(view)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda value: middleware(request_with_id(value)), ["a", "b"]))
    assert [response.content.decode() for response in responses] == ["a", "b"]
    assert get_correlation_id() is None


def test_existing_opaque_id_is_preserved():
    response = CorrelationMiddleware(lambda request: HttpResponse(request.correlation_id))(
        request_with_id("gateway/abc==")
    )
    assert response.content == b"gateway/abc=="
    assert response["X-Correlation-Id"] == "gateway/abc=="


def test_json_logging_uses_template_and_exact_fields():
    formatter = JsonFormatter(service="matching", instance="worker-1")
    logger = logging.Logger("test.platform", level=logging.INFO)
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    def view(request):
        request.method = "GET"
        request.caller = "shipper"
        request.resolver_match = SimpleNamespace(route="loads/<int:load_id>")
        request.path = "/loads/123"
        logger.info("completed", extra={"status": 200, "duration_ms": 12})
        log_client_call(logger, target="escrow", attempts=2, duration_ms=25)
        return HttpResponse()

    try:
        CorrelationMiddleware(view)(request_with_id("log-id"))
    finally:
        logger.removeHandler(handler)
    server, outbound = [json.loads(line) for line in stream.getvalue().splitlines()]
    fields = {
        "ts",
        "service",
        "instance",
        "correlationId",
        "caller",
        "method",
        "route",
        "status",
        "durationMs",
    }
    assert set(server) == fields
    assert server["route"] == "loads/<int:load_id>"
    assert server["correlationId"] == "log-id"
    assert server["caller"] == "shipper"
    assert server["durationMs"] == 12
    assert datetime.fromisoformat(server["ts"]).utcoffset() == timedelta(0)
    assert set(outbound) == fields | {"target", "attempts"}
    assert (outbound["target"], outbound["attempts"], outbound["durationMs"]) == ("escrow", 2, 25)
    assert outbound["correlationId"] == "log-id"


def test_logging_outside_request_has_id_and_no_raw_path():
    record = logging.makeLogRecord({"msg": "startup", "pathname": "/private"})
    body = json.loads(JsonFormatter(service="s", instance="i").format(record))
    assert UUID(body["correlationId"]).version == 4
    assert body["route"] is None
    assert body["status"] is None
    assert "/private" not in json.dumps(body)


def test_health_and_readiness_are_separate():
    request = RequestFactory().get("/health")
    state = ShutdownState()

    def failed_database():
        raise RuntimeError("private connection details")

    ready = make_ready_view(state, failed_database)
    assert health(request).status_code == 200
    response = ready(request)
    assert response.status_code == 503
    assert json.loads(response.content) == {"status": "not_ready"}
    assert health(request).status_code == 200
    assert make_ready_view(state, lambda: True)(request).status_code == 200


def test_shutdown_before_and_during_database_check():
    request = RequestFactory().get("/ready")
    state = ShutdownState()

    calls = []

    def database_check():
        calls.append(True)
        state.begin_shutdown()
        return True

    ready = make_ready_view(state, database_check)
    assert ready(request).status_code == 503
    assert ready(request).status_code == 503
    assert len(calls) == 1
    assert health(request).status_code == 200


def test_default_database_check(monkeypatch):
    import django.db

    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (1,)
    monkeypatch.setattr(django.db, "connection", connection)
    assert check_database() is True
    cursor.execute.assert_called_once_with("SELECT 1")


def test_default_database_failure_returns_unready(monkeypatch):
    import django.db

    connection = MagicMock()
    connection.cursor.side_effect = django.db.OperationalError("unavailable")
    monkeypatch.setattr(django.db, "connection", connection)
    response = make_ready_view(ShutdownState())(RequestFactory().get("/ready"))
    assert response.status_code == 503
    assert b"unavailable" not in response.content


def test_django_routes_and_middleware():
    with override_settings(ROOT_URLCONF=__name__):
        client = Client()
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        assert client.post("/ready").status_code == 405
        response = client.get("/loads/42", HTTP_X_CORRELATION_ID="trace-42")
        assert response.content == b"trace-42"
        assert response["X-Correlation-Id"] == "trace-42"


def test_django_completion_log_uses_resolved_route(caplog):
    logger = logging.getLogger("freight_platform.request")
    stream = StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service="matching", instance="worker-1"))
    logger.addHandler(handler)
    try:
        with (
            caplog.at_level(logging.INFO, logger=logger.name),
            override_settings(ROOT_URLCONF=__name__),
        ):
            response = Client().get("/loads/42", HTTP_X_CORRELATION_ID="trace-42")
    finally:
        logger.removeHandler(handler)
    body = json.loads(stream.getvalue())
    assert response.status_code == 200
    assert body["route"] == "loads/<int:load_id>"
    assert body["method"] == "GET"
    assert body["status"] == 200
    assert body["caller"] == "shipper"
    assert body["correlationId"] == "trace-42"
    assert body["durationMs"] >= 0


def test_drf_adapter_when_installed():
    pytest.importorskip("rest_framework")
    response = drf_exception_handler(PlatformError("CONFLICT", "conflict", 409), {})
    assert response.status_code == 409
    assert response.data["error"] == "CONFLICT"
    assert drf_exception_handler(RuntimeError("unknown"), {}) is None


@pytest.mark.parametrize("message", [None, 123, {}, [], object()])
def test_error_rejects_non_string_messages(message):
    with pytest.raises(ValueError, match="message"):
        PlatformError("BAD_REQUEST", message, 400)


def test_error_accepts_http_status_enum():
    error = PlatformError("CONFLICT", "Conflict", HTTPStatus.CONFLICT)
    assert type(error.status_code) is int
    assert error.as_dict()["status"] == 409


@pytest.mark.parametrize("status", [True, 399, 600, 409.0, "409", None])
def test_error_rejects_invalid_status(status):
    with pytest.raises(ValueError, match="status_code"):
        PlatformError("CONFLICT", "Conflict", status)


def test_drf_standard_errors_preserve_envelope_and_headers():
    pytest.importorskip("rest_framework")
    from rest_framework.exceptions import AuthenticationFailed, NotFound, Throttled, ValidationError

    auth = AuthenticationFailed("Invalid token")
    auth.auth_header = 'Bearer realm="api"'
    cases = [
        (NotFound(), 404, "NOT_FOUND", None),
        (NotFound("Missing load", code="load_missing"), 404, "LOAD_MISSING", None),
        (ValidationError({"load": ["Invalid load"]}), 400, "VALIDATION_ERROR", None),
        (auth, 401, "AUTHENTICATION_FAILED", ("WWW-Authenticate", 'Bearer realm="api"')),
        (Throttled(wait=3), 429, "THROTTLED", ("Retry-After", "3")),
    ]

    def view(request):
        for exc, status, code, header in cases:
            response = drf_exception_handler(exc, {})
            assert response.status_code == status
            assert set(response.data) == {
                "timestamp",
                "status",
                "error",
                "correlationId",
                "message",
            }
            assert response.data["status"] == status
            assert response.data["error"] == code
            assert response.data["correlationId"] == "drf-id"
            assert isinstance(response.data["message"], str)
            if isinstance(exc, ValidationError):
                assert "load" in response.data["message"]
                assert "Invalid load" in response.data["message"]
            if header:
                assert response[header[0]] == header[1]
        return HttpResponse()

    CorrelationMiddleware(view)(request_with_id("drf-id"))


@pytest.mark.parametrize("fail", [False, True])
def test_stream_context_and_cleanup(fail):
    seen = []

    def stream():
        try:
            seen.append(get_correlation_id())
            yield b"first"
            if fail:
                raise RuntimeError("stream failed")
            yield get_correlation_id().encode()
        finally:
            seen.append(get_correlation_id())

    response = CorrelationMiddleware(lambda request: StreamingHttpResponse(stream()))(
        request_with_id("stream-id")
    )
    iterator = iter(response.streaming_content)
    assert next(iterator) == b"first"
    assert get_correlation_id() is None
    if fail:
        with pytest.raises(RuntimeError, match="stream failed"):
            next(iterator)
    else:
        assert list(iterator) == [b"stream-id"]
    assert seen == ["stream-id", "stream-id"]
    assert get_correlation_id() is None
    response.close()


def test_async_stream_context_and_cleanup():
    seen = []

    async def stream():
        try:
            await asyncio.sleep(0)
            seen.append(get_correlation_id())
            yield b"chunk"
            raise RuntimeError("async stream failed")
        finally:
            seen.append(get_correlation_id())

    async def consume():
        response = CorrelationMiddleware(lambda request: StreamingHttpResponse(stream()))(
            request_with_id("async-id")
        )
        iterator = aiter(response.streaming_content)
        assert await anext(iterator) == b"chunk"
        assert get_correlation_id() is None
        with pytest.raises(RuntimeError, match="async stream failed"):
            await anext(iterator)
        assert get_correlation_id() is None
        response.close()

    asyncio.run(consume())
    assert seen == ["async-id", "async-id"]


def test_stream_close_runs_generator_cleanup_with_context():
    seen = []

    def stream():
        try:
            yield b"first"
            yield b"second"
        finally:
            seen.append(get_correlation_id())

    response = CorrelationMiddleware(lambda request: StreamingHttpResponse(stream()))(
        request_with_id("close-id")
    )
    assert next(iter(response.streaming_content)) == b"first"
    response.close()
    assert seen == ["close-id"]
    assert get_correlation_id() is None


def test_concurrent_django_async_requests():
    async def run():
        client = AsyncClient()
        responses = await asyncio.gather(
            *(client.get("/async", headers={"X-Correlation-Id": value}) for value in ("a", "b"))
        )
        assert [response.content for response in responses] == [b"a", b"b"]
        assert [response["X-Correlation-Id"] for response in responses] == ["a", "b"]
        assert get_correlation_id() is None

    with override_settings(ROOT_URLCONF=__name__):
        asyncio.run(run())


def test_deferred_log_record_retains_request_metadata():
    formatter = JsonFormatter(service="matching", instance="worker-1")
    queue = Queue()
    logger = logging.Logger("queued-test", logging.INFO)
    logger.addHandler(QueueHandler(queue))

    def view(request):
        request.method = "GET"
        request.caller = "shipper"
        request.resolver_match = SimpleNamespace(route="loads/<int:load_id>")
        logger.info("queued", extra={"status": 200})
        return HttpResponse()

    CorrelationMiddleware(view)(request_with_id("queued-id"))
    assert get_correlation_id() is None
    body = json.loads(formatter.format(queue.get_nowait()))
    assert body["correlationId"] == "queued-id"
    assert body["caller"] == "shipper"
    assert body["method"] == "GET"
    assert body["route"] == "loads/<int:load_id>"
    assert body["status"] == 200
    assert body["durationMs"] >= 0


def test_cancelled_asgi_send_closes_async_stream():
    seen = []

    async def run():
        sending = asyncio.Event()

        async def stream():
            try:
                yield b"first"
                yield b"second"
            finally:
                seen.append(get_correlation_id())

        response = CorrelationMiddleware(lambda request: StreamingHttpResponse(stream()))(
            request_with_id("cancel-id")
        )

        async def send(message):
            if message["type"] == "http.response.body":
                sending.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(ASGIHandler().send_response(response, send))
        await sending.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        response.close()
        assert get_correlation_id() is None
        assert seen == ["cancel-id"]

    asyncio.run(run())


def test_explicit_async_response_close():
    seen = []

    async def run():
        async def stream():
            try:
                yield b"first"
                yield b"second"
            finally:
                seen.append(get_correlation_id())

        response = CorrelationMiddleware(lambda request: StreamingHttpResponse(stream()))(
            request_with_id("close-id")
        )
        iterator = aiter(response)
        assert await anext(iterator) == b"first"
        await iterator.aclose()
        await response.aclose()
        response.close()
        assert seen == ["close-id"]
        assert get_correlation_id() is None

    asyncio.run(run())


def test_sync_close_schedules_unstarted_async_iterator_cleanup():
    async def run():
        closed = asyncio.Event()
        calls = []

        class Stream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return b"chunk"

            async def aclose(self):
                assert get_correlation_id() == "close-id"
                calls.append(True)
                await asyncio.sleep(0)
                closed.set()

        response = CorrelationMiddleware(lambda request: StreamingHttpResponse(Stream()))(
            request_with_id("close-id")
        )
        response.close()
        response.close()
        await asyncio.wait_for(closed.wait(), timeout=1)
        await response.aclose()
        assert len(calls) == 1
        assert get_correlation_id() is None

    asyncio.run(run())


def test_queued_django_error_log_snapshots_after_middleware():
    queue = Queue()
    logger = logging.getLogger("django.request")
    handler = QueueHandler(queue)
    logger.addHandler(handler)
    try:
        with override_settings(ROOT_URLCONF=__name__):
            response = Client().get("/missing", HTTP_X_CORRELATION_ID="original-id")
        assert response.status_code == 404
        record = queue.get_nowait()
    finally:
        logger.removeHandler(handler)
    record.request.correlation_id = "changed-id"
    record.request.method = "CHANGED"
    body = json.loads(JsonFormatter(service="s", instance="i").format(record))
    assert body["correlationId"] == "original-id"
    assert body["method"] == "GET"
    assert body["status"] == 404


def test_detached_task_does_not_inherit_request_context():
    async def run():
        async def inspect_context():
            return get_correlation_id()

        def view(request):
            assert get_correlation_id() == "parent-id"
            request.task = create_detached_task(inspect_context())
            return HttpResponse()

        request = request_with_id("parent-id")
        CorrelationMiddleware(view)(request)
        assert await request.task is None

    asyncio.run(run())


def test_file_response_preserves_wsgi_file_wrapper():
    file = BytesIO(b"file data")
    request = request_with_id("file-id")
    request.META["wsgi.file_wrapper"] = object()
    response = CorrelationMiddleware(lambda request: FileResponse(file))(request)
    assert response.file_to_stream is file
    assert response["X-Correlation-Id"] == "file-id"
    response.close()
    assert file.closed


def test_wsgi_handler_uses_native_file_wrapper(monkeypatch):
    file = BytesIO(b"file data")
    request = RequestFactory().get("/download", HTTP_X_CORRELATION_ID="file-id")
    calls = []

    def file_wrapper(filelike, block_size):
        calls.append((filelike, block_size))
        return filelike

    request.META["wsgi.file_wrapper"] = file_wrapper
    middleware = CorrelationMiddleware(lambda request: FileResponse(file))
    handler = WSGIHandler()
    monkeypatch.setattr(handler, "get_response", middleware)
    result = handler(request.environ, lambda status, headers: None)
    assert result is file
    assert calls[0][0] is file
    assert result.read() == b"file data"
    result.close()
    assert file.closed


def test_drf_errors_roll_back_atomic_requests(monkeypatch):
    pytest.importorskip("rest_framework")
    from django.db import connections
    from django.db.utils import ConnectionHandler
    from rest_framework.exceptions import ValidationError
    from rest_framework.views import APIView

    alias = "platform_rollback_test"
    database = ConnectionHandler(
        {
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": ":memory:",
                "ATOMIC_REQUESTS": True,
            }
        }
    ).settings["default"]
    monkeypatch.setitem(connections.databases, alias, database)
    connection = connections[alias]

    class WriteView(APIView):
        authentication_classes = []
        permission_classes = []
        throttle_classes = []

        def get_exception_handler(self):
            return drf_exception_handler

        def post(self, request, kind):
            assert connection.in_atomic_block
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO rollback_probe (value) VALUES (1)")
                cursor.execute("SELECT COUNT(*) FROM rollback_probe")
                assert cursor.fetchone()[0] == 1
            if kind == "platform":
                raise PlatformError("CONFLICT", "Conflict", 409)
            raise ValidationError("Invalid input")

    try:
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE rollback_probe (value INTEGER NOT NULL)")
        with override_settings(
            ROOT_URLCONF=(path("write/<str:kind>", WriteView.as_view()),),
            REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
        ):
            for kind, status in (("platform", 409), ("validation", 400)):
                response = Client().post(f"/write/{kind}", HTTP_X_CORRELATION_ID="rollback-id")
                assert response.status_code == status
                assert response.json()["correlationId"] == "rollback-id"
                with connection.cursor() as cursor:
                    cursor.execute("SELECT COUNT(*) FROM rollback_probe")
                    assert cursor.fetchone()[0] == 0
    finally:
        if connection.connection is not None:
            connection.connection.close()
        del connections[alias]
