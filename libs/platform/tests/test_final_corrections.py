"""Regression tests for the final correction pass."""

import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.mark.parametrize("failure", ["verify", "factory", "unexpected", "success"])
def test_bearer_identity_cleanup(django_app_for_review, failure):
    from django.test import RequestFactory, override_settings
    from freight_platform.audit import actor_identity
    from freight_platform.authentication import BearerAuthentication
    from freight_platform.errors import PlatformError
    from rest_framework.request import Request

    session = SimpleNamespace(pk=uuid4(), role="ADMIN", is_authenticated=True)
    principal = SimpleNamespace(pk=uuid4(), role="SHIPPER", is_authenticated=True)
    raw = RequestFactory().post("/", HTTP_AUTHORIZATION="Bearer token")
    raw.user = session

    def verify(_):
        if failure == "verify":
            raise PlatformError("INVALID_TOKEN", "Invalid token", 401)
        return {"sub": "verified"}

    def factory(_):
        if failure == "factory":
            raise PlatformError("INVALID_TOKEN", "Invalid token", 401)
        if failure == "unexpected":
            raise RuntimeError("factory unavailable")
        return principal

    with override_settings(
        FREIGHT_TOKEN_VERIFIER=SimpleNamespace(verify=verify),
        FREIGHT_TOKEN_PRINCIPAL_FACTORY=factory,
    ):
        request = Request(raw, authenticators=[BearerAuthentication()])
        if failure == "success":
            assert request.user is principal
            assert actor_identity(raw) == (principal.pk, "SHIPPER")
        else:
            with pytest.raises((PlatformError, RuntimeError)):
                _ = request.user
            assert actor_identity(raw) == (None, None)


def test_forward_plan_guard_runs_before_operations(django_app_for_review, monkeypatch):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.db.migrations import Migration
    from django.db.migrations.executor import MigrationExecutor
    from django.db.migrations.graph import MigrationGraph

    graph = MigrationGraph()
    for app, name in [
        ("freight_platform", "0001"),
        ("freight_platform", "0002"),
        ("loads", "0001"),
        ("loads", "0002"),
    ]:
        graph.add_node((app, name), Migration(name, app))
    graph.add_dependency(None, ("freight_platform", "0002"), ("freight_platform", "0001"))
    graph.add_dependency(None, ("loads", "0001"), ("freight_platform", "0001"))
    graph.add_dependency(None, ("loads", "0002"), ("loads", "0001"))
    plan = [
        (graph.nodes[node], True) for node in graph.backwards_plan(("freight_platform", "0001"))
    ]
    assert plan[0][0].app_label == "loads"
    executed = []
    monkeypatch.setattr(MigrationExecutor, "migration_plan", lambda *a, **kw: plan)
    monkeypatch.setattr(MigrationExecutor, "migrate", lambda *a, **kw: executed.append(True))
    with pytest.raises(CommandError, match="Forward-only"):
        call_command("migrate", "freight_platform", "zero", verbosity=0)
    assert not executed


def test_resource_ids_preserve_text_and_uuid(django_app_for_review):
    from freight_platform.audit import set_audit_resource

    request = SimpleNamespace()
    value = uuid4()
    set_audit_resource(request, value)
    assert request._platform_audit_resource == str(value)
    set_audit_resource(request, "external-load-123")
    assert request._platform_audit_resource == "external-load-123"
    set_audit_resource(request, "bad" + chr(10) + "identifier")
    assert request._platform_audit_resource is None


def test_retry_schedule_and_safe_log(monkeypatch):
    import json

    from freight_platform import outbox
    from freight_platform.logging import JsonFormatter

    now = [100.0]
    monkeypatch.setattr(outbox, "monotonic", lambda: now[0])
    key = ("default", 17)
    outbox._defer(key, 1)
    assert outbox._deferred(key)
    now[0] += 1
    assert not outbox._deferred(key)
    outbox._defer(key, 100)
    now[0] += 59
    assert outbox._deferred(key)
    now[0] += 1
    assert not outbox._deferred(key)
    record = logging.makeLogRecord({"outbox_id": 17, "failure_category": "unroutable"})
    data = json.loads(JsonFormatter(service="test", instance="one").format(record))
    assert data["outboxId"] == 17 and data["failureCategory"] == "unroutable"


def test_ack_loss_can_duplicate_retry_transfer():
    from freight_platform.consumer import Consumer

    class Failing(Consumer):
        def process(self, body):
            raise ValueError("failed")

    class Channel:
        def __init__(self):
            self.sent = []
            self.fail = True

        def basic_publish(self, **kwargs):
            self.sent.append(kwargs["properties"].headers["x-attempt"])
            return True

        def basic_ack(self, **kwargs):
            if self.fail:
                self.fail = False
                raise OSError("ack lost")

    consumer = Failing("escrow.q.in", None)
    channel = Channel()
    props = SimpleNamespace(headers={}, delivery_mode=2)
    method = SimpleNamespace(delivery_tag=1)
    with pytest.raises(OSError):
        consumer.on_message(channel, method, props, b"bad")
    consumer.on_message(channel, method, props, b"bad")
    assert channel.sent == [1, 1]


def test_replay_rechecks_after_conflict(django_app_for_review, monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from freight_platform import idempotency

    allowed = [True]
    request = SimpleNamespace(
        user=SimpleNamespace(pk=uuid4(), role="SHIPPER", is_authenticated=True),
        headers={"Idempotency-Key": "example-key"},
        content_type="application/json",
        data={},
        path="/loads",
        method="POST",
    )
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    values = iter([None, (idempotency.request_body_digest({}), "POST", "/loads", 200, "{}")])

    def fetch():
        allowed[0] = False
        return next(values)

    cursor.fetchone.side_effect = fetch
    connection = MagicMock()
    connection.cursor.return_value = cursor
    monkeypatch.setattr(idempotency, "connections", {"default": connection})
    monkeypatch.setattr(idempotency.transaction, "atomic", lambda **kwargs: nullcontext())
    operation = MagicMock()
    response = idempotency.execute_idempotent(request, operation, authorize=lambda _: allowed[0])
    assert response.status_code == 403
    operation.assert_not_called()
