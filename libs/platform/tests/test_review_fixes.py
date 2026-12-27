"""Regression checks for the independent T02 review."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from freight_platform.events import make_envelope, validate_envelope
from test_outbox import sample


def test_outbox_unroutable_does_not_starve_later_pages(monkeypatch, django_app_for_review):
    from freight_platform import outbox

    rows = [
        SimpleNamespace(
            id=i,
            exchange="escrow.events",
            routing_key="bad" if i <= 105 else "good",
            payload={},
            attempts=0,
            sent_at=None,
            save=MagicMock(),
        )
        for i in range(1, 107)
    ]

    class Query:
        def using(self, _):
            return self

        def select_for_update(self, **kwargs):
            assert kwargs == {"skip_locked": True}
            return self

        def filter(self, *, sent_at__isnull, id__gt):
            self.filtered = [r for r in rows if r.sent_at is None and r.id > id__gt]
            return self

        def order_by(self, field):
            assert field == "id"
            return self

        def __getitem__(self, key):
            return self.filtered[key]

    class Broker:
        def publish(self, _exchange, key, _payload):
            if key == "bad":
                raise outbox.UnroutablePublication

    monkeypatch.setattr(outbox.OutboxEvent, "objects", Query())
    monkeypatch.setattr(outbox.transaction, "atomic", lambda **kwargs: nullcontext())
    monkeypatch.setattr(outbox.timezone, "now", lambda: "sent")
    assert outbox.publish_pending(Broker()) == 1
    assert all(r.sent_at is None and r.attempts == 1 for r in rows[:-1])
    assert rows[-1].sent_at == "sent"
    assert outbox.publish_pending(Broker()) == 0
    monkeypatch.setattr(outbox, "monotonic", lambda: float("inf"))
    assert outbox.publish_pending(SimpleNamespace(publish=lambda *_: None)) == 100
    assert outbox.publish_pending(SimpleNamespace(publish=lambda *_: None)) == 5
    assert all(r.sent_at == "sent" for r in rows)


@pytest.mark.parametrize("fail", [False, True])
def test_jwks_cached_reads_do_not_wait_for_refresh(monkeypatch, fail):
    pytest.importorskip("jwt")
    from freight_platform.jwt import JwksCache

    started, release = Event(), Event()
    clock = [0]
    calls = []

    def fetch(_):
        calls.append(1)
        if len(calls) == 1:
            return {"keys": [{"kty": "RSA", "kid": "old"}]}
        started.set()
        assert release.wait(5)
        if fail:
            raise OSError("offline")
        return {"keys": [{"kty": "RSA", "kid": "new"}]}

    monkeypatch.setattr(
        "freight_platform.jwt.jwt.PyJWK.from_dict",
        lambda item, **kwargs: SimpleNamespace(key=item["kid"]),
    )
    cache = JwksCache("unused", fetch=fetch, clock=lambda: clock[0])
    assert cache.initialize(attempts=1)
    clock[0] = 30
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(cache.key, "new")
        try:
            assert started.wait(2)
            other = pool.submit(cache.key, "new")
            known = pool.submit(cache.key, "old")
            assert known.result(timeout=1) == "old"
            assert cache.age_seconds() == 30
        finally:
            release.set()
        if fail:
            from freight_platform.errors import PlatformError

            for future in (first, other):
                with pytest.raises(PlatformError):
                    future.result(timeout=2)
            assert cache.key("old") == "old"
        else:
            assert first.result(timeout=2) == other.result(timeout=2) == "new"
    assert len(calls) == 2


def test_jwks_initialize_retries_and_preserves_keys_on_failure(monkeypatch):
    pytest.importorskip("jwt")
    from freight_platform.jwt import JwksCache

    clock, calls = [0], []

    def fetch(_):
        calls.append(1)
        if len(calls) != 2:
            raise OSError("offline")
        return {"keys": [{"kty": "RSA", "kid": "known"}]}

    monkeypatch.setattr(
        "freight_platform.jwt.jwt.PyJWK.from_dict",
        lambda item, **kwargs: SimpleNamespace(key=item["kid"]),
    )
    cache = JwksCache("unused", fetch=fetch, clock=lambda: clock[0])
    assert cache.initialize(
        attempts=2, sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    clock[0] += 30
    from freight_platform.errors import PlatformError

    with pytest.raises(PlatformError):
        cache.key("unknown")
    assert cache.key("known") == "known"
    assert not cache.initialize(attempts=1)
    assert len(calls) == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("loadId", {}),
        ("shipperId", []),
        ("reason", {"token": "secret"}),
        ("reason", "password=secret"),
        ("reason", "Bearer abc"),
        ("reason", "BAD_ENUM"),
    ],
)
def test_invalid_event_data_is_rejected(field, value):
    event = sample()
    event["data"][field] = value
    with pytest.raises(ValueError):
        validate_envelope(event)


def test_event_amounts_and_milestone_stream():
    data = {
        "loadId": str(uuid4()),
        "holdId": str(uuid4()),
        "reason": "HOLD_EXPIRED",
        "amountMinor": 10,
    }
    make_envelope("escrow.refunded", "escrow", data)
    for value in (True, -1, 0, 1.5, {}, 2**63):
        with pytest.raises(ValueError):
            make_envelope("escrow.refunded", "escrow", data | {"amountMinor": value})
    milestone = {
        "shipmentId": str(uuid4()),
        "loadId": str(uuid4()),
        "eventId": str(uuid4()),
        "stream": "CUSTOMS",
        "sequenceNo": 1,
        "type": "LOADED",
        "occurredAt": "2026-01-01T00:00:00Z",
    }
    with pytest.raises(ValueError):
        make_envelope("shipment.milestone.recorded", "shipment", milestone)
    make_envelope("shipment.milestone.recorded", "shipment", milestone | {"stream": "TRANSPORT"})


def test_dispute_free_text_rejects_credentials():
    data = {
        "shipmentId": str(uuid4()),
        "loadId": str(uuid4()),
        "awardId": str(uuid4()),
        "openedBy": str(uuid4()),
        "reason": "Delivery condition disputed",
    }
    make_envelope("delivery.disputed", "shipment", data)
    for reason in ("password=secret", "Bearer abc", {"token": "secret"}):
        with pytest.raises(ValueError):
            make_envelope("delivery.disputed", "shipment", data | {"reason": reason})
    event = make_envelope("delivery.disputed", "shipment", data)
    for field in ("producer", "correlationId"):
        with pytest.raises(ValueError):
            validate_envelope(event | {field: "token=secret"})


def test_replay_checks_authorization_with_mocked_storage(monkeypatch, django_app_for_review):
    from freight_platform import idempotency

    request = SimpleNamespace(
        user=SimpleNamespace(pk=uuid4(), role="SHIPPER", is_authenticated=True),
        headers={"Idempotency-Key": "example-key"},
        content_type="application/json",
        data={},
        path="/loads/1",
        method="POST",
    )
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.fetchone.side_effect = lambda: next(values, None)
    connection = MagicMock()
    connection.cursor.return_value = cursor
    monkeypatch.setattr(idempotency.transaction, "atomic", lambda **kwargs: nullcontext())
    monkeypatch.setattr(idempotency, "connections", {"default": connection})
    values = iter(
        [None, (idempotency.request_body_digest({}), "POST", "/loads/1", 200, '{"id": 1}')]
    )
    operation = MagicMock()
    assert idempotency.execute_idempotent(request, operation).status_code == 403
    values = iter(
        [None, (idempotency.request_body_digest({}), "POST", "/loads/1", 200, '{"id": 1}')]
    )
    assert (
        idempotency.execute_idempotent(request, operation, authorize=lambda _: False).status_code
        == 403
    )
    assert idempotency.execute_idempotent(request, operation, authorize=lambda _: True).data == {
        "id": 1
    }
    operation.assert_not_called()


def test_failed_bearer_clears_existing_session_principal(django_app_for_review):
    from django.test import RequestFactory
    from freight_platform.audit import actor_identity
    from freight_platform.authentication import BearerAuthentication
    from freight_platform.errors import PlatformError
    from rest_framework.request import Request

    raw = RequestFactory().post("/", HTTP_AUTHORIZATION="Bearer")
    raw.user = SimpleNamespace(pk=uuid4(), role="ADMIN", is_authenticated=True)
    request = Request(raw, authenticators=[BearerAuthentication()])
    with pytest.raises(PlatformError):
        _ = request.user
    assert actor_identity(raw) == (None, None)


def test_bearer_failure_and_success_preserve_authentication_policy(django_app_for_review):
    from django.test import RequestFactory, override_settings
    from freight_platform.audit import actor_identity
    from freight_platform.authentication import BearerAuthentication
    from freight_platform.errors import PlatformError
    from rest_framework.request import Request

    principal = SimpleNamespace(pk=uuid4(), role="SHIPPER", is_authenticated=True)
    session = SimpleNamespace(pk=uuid4(), role="ADMIN", is_authenticated=True)
    verifier = MagicMock()

    def request(header):
        raw = RequestFactory().post("/", **({"HTTP_AUTHORIZATION": header} if header else {}))
        raw.user = session
        return raw, Request(raw, authenticators=[BearerAuthentication()])

    with override_settings(
        FREIGHT_TOKEN_VERIFIER=verifier, FREIGHT_TOKEN_PRINCIPAL_FACTORY=lambda _: principal
    ):
        verifier.verify.side_effect = PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        raw, req = request("Bearer invalid")
        with pytest.raises(PlatformError):
            _ = req.user
        assert actor_identity(raw) == (None, None)
        verifier.verify.side_effect = None
        verifier.verify.return_value = {"sub": "verified"}
        raw, req = request("Bearer valid")
        assert req.user is principal
        assert actor_identity(raw) == (principal.pk, "SHIPPER")
        raw, req = request("")
        assert BearerAuthentication().authenticate(req) is None
        assert actor_identity(raw) == (session.pk, "ADMIN")


def test_forward_only_guard_is_irreversible():
    from importlib import import_module

    migration = import_module("freight_platform.migrations.0002_forward_only").Migration
    assert migration.dependencies == [("freight_platform", "0001_initial")]
    assert not migration.operations[0].reversible
