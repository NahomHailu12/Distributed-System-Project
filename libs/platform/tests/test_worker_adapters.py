"""Focused tests for AMQP and Django adapters."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_outbox import sample


@pytest.fixture
def django_app():
    import django
    from django.apps import apps
    from django.conf import settings
    from django.test import override_settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test",
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        )
    if not apps.ready:
        django.setup()
    with override_settings(INSTALLED_APPS=["freight_platform.apps.FreightPlatformConfig"]):
        yield


def test_publisher_confirms_and_closes_on_failure(monkeypatch, django_app):
    pika = pytest.importorskip("pika")
    from freight_platform.outbox import ConfirmedPublisher

    connection = MagicMock(is_open=True)
    channel = connection.channel.return_value
    monkeypatch.setattr(pika, "BlockingConnection", lambda _: connection)
    publisher = ConfirmedPublisher(object())
    event = sample()
    publisher.publish("matching.events", event["type"], event)
    channel.confirm_delivery.assert_called_once()
    assert channel.basic_publish.call_args.kwargs["mandatory"] is True
    assert channel.basic_publish.call_args.kwargs["properties"].delivery_mode == 2
    channel.basic_publish.side_effect = OSError("disconnected")
    with pytest.raises(OSError):
        publisher.publish("matching.events", event["type"], event)
    connection.close.assert_called_once()


def test_topology_retry_ttl_and_prefetch():
    from freight_platform.consumer import PREFETCH, declare_topology

    channel = MagicMock()
    declare_topology(channel)
    retries = [
        call.kwargs
        for call in channel.queue_declare.call_args_list
        if call.kwargs["queue"].endswith(".retry")
    ]
    assert len(retries) == 4 and PREFETCH == 20
    assert all(call["arguments"]["x-message-ttl"] == 2000 for call in retries)


def test_bearer_adapter_and_metrics_middleware(django_app):
    pytest.importorskip("rest_framework")
    from django.conf import settings
    from django.test import override_settings
    from freight_platform.authentication import BearerAuthentication
    from freight_platform.errors import PlatformError
    from freight_platform.metrics import MetricsMiddleware

    if not settings.configured:
        settings.configure(SECRET_KEY="test")
    verifier = MagicMock()
    verifier.verify.return_value = {"sub": "user", "roles": ["SHIPPER"]}
    principal = SimpleNamespace(pk="user")
    metrics = MagicMock()
    with override_settings(
        FREIGHT_TOKEN_VERIFIER=verifier,
        FREIGHT_TOKEN_PRINCIPAL_FACTORY=lambda _: principal,
        FREIGHT_PLATFORM_METRICS=metrics,
    ):
        auth = BearerAuthentication()
        assert auth.authenticate(SimpleNamespace(headers={})) is None
        with pytest.raises(PlatformError):
            auth.authenticate(SimpleNamespace(headers={"Authorization": "Bearer"}))
        assert (
            auth.authenticate(SimpleNamespace(headers={"Authorization": "Bearer token"}))[0]
            == principal
        )
        request = SimpleNamespace(method="GET", resolver_match=SimpleNamespace(route="loads/"))
        response = MetricsMiddleware(lambda _: SimpleNamespace(status_code=200))(request)
        assert response.status_code == 200
        assert metrics.record_http.call_args.args[:4] == ("loads/", "GET", 200, None)


def test_outbox_rejects_wrong_exchange(outbox_pg):
    from django.db import transaction
    from freight_platform.outbox import enqueue_event

    with transaction.atomic(using=outbox_pg), pytest.raises(ValueError, match="Exchange"):
        enqueue_event(sample(), "escrow.events", using=outbox_pg)


def test_broker_secret_file_configuration(django_app, tmp_path):
    pytest.importorskip("pika")
    from django.test import override_settings
    from freight_platform.amqp import connection_parameters

    secret = tmp_path / "broker-url"
    secret.write_text("amqp://guest:guest@localhost/%2F", encoding="utf-8")
    with override_settings(FREIGHT_AMQP_URL_FILE=secret):
        assert connection_parameters().host == "localhost"
    with override_settings(FREIGHT_AMQP_URL_FILE=None), pytest.raises(RuntimeError):
        connection_parameters()


def test_worker_commands_delegate_and_restore_signals(monkeypatch, django_app):
    from freight_platform.management.commands import run_consumer, run_outbox_publisher

    consumer = MagicMock()
    factory = MagicMock(return_value=consumer)
    monkeypatch.setattr(run_consumer, "Consumer", factory)
    monkeypatch.setattr(run_consumer, "import_string", lambda _: "handler")
    monkeypatch.setattr(run_consumer, "connection_parameters", lambda: "parameters")
    run_consumer.Command().handle(queue="escrow.q.in", handler="service.handle", database="default")
    factory.assert_called_once_with("escrow.q.in", "handler", using="default")
    consumer.run.assert_called_once_with("parameters")

    signal = MagicMock(return_value="previous")
    publisher = MagicMock()
    run = MagicMock()
    monkeypatch.setattr(run_outbox_publisher.signal, "signal", signal)
    monkeypatch.setattr(run_outbox_publisher, "ConfirmedPublisher", publisher)
    monkeypatch.setattr(run_outbox_publisher, "connection_parameters", lambda: "parameters")
    monkeypatch.setattr(run_outbox_publisher, "run_publisher", run)
    run_outbox_publisher.Command().handle(database="default")
    publisher.assert_called_once_with("parameters")
    assert run.call_args.kwargs["using"] == "default"
    assert signal.call_count == 4
