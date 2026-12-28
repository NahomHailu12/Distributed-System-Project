"""Outbox tests. Set FREIGHT_TEST_POSTGRES_DSN for PostgreSQL 16 integration."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from uuid import uuid4

import pytest
from freight_platform.events import make_envelope, validate_envelope


def sample():
    return make_envelope(
        "load.cancelled",
        "matching",
        {"loadId": str(uuid4()), "shipperId": str(uuid4()), "reason": "SHIPPER"},
        correlation_id="test-correlation",
    )


def test_envelope_validation():
    event = sample()
    assert validate_envelope(event) == event
    for change in (
        {"version": 2},
        {"type": "unknown.event"},
        {"data": {}},
        {"occurredAt": "yesterday"},
        {"eventId": "bad"},
    ):
        with pytest.raises(ValueError):
            validate_envelope(event | change)


@pytest.fixture
def outbox_db(outbox_pg):
    from freight_platform.models import OutboxEvent

    OutboxEvent.objects.using(outbox_pg).all().delete()
    return outbox_pg


def test_rollback_and_confirm_recovery(outbox_db, monkeypatch):
    from django.db import transaction
    from freight_platform import outbox
    from freight_platform.models import OutboxEvent
    from freight_platform.outbox import enqueue_event, publish_pending

    with pytest.raises(RuntimeError):
        enqueue_event(sample(), "matching.events", using=outbox_db)
    with transaction.atomic(using=outbox_db):
        enqueue_event(sample(), "matching.events", using=outbox_db)
        transaction.set_rollback(True, using=outbox_db)
    assert not OutboxEvent.objects.using(outbox_db).exists()
    with transaction.atomic(using=outbox_db):
        event = enqueue_event(sample(), "matching.events", using=outbox_db)

    class Broker:
        def __init__(self):
            self.messages = []
            self.fail = True

        def publish(self, exchange, key, payload):
            if self.fail:
                raise OSError("unavailable")
            self.messages.append((exchange, key, payload))

    broker = Broker()
    assert publish_pending(broker, using=outbox_db) == 0
    event.refresh_from_db(using=outbox_db)
    assert event.sent_at is None and event.attempts == 1
    broker.fail = False
    # Advance past the retry deadline without sleeping.
    monkeypatch.setattr(outbox, "monotonic", lambda: float("inf"))
    assert publish_pending(broker, using=outbox_db) == 1
    assert publish_pending(broker, using=outbox_db) == 0
    event.refresh_from_db(using=outbox_db)
    assert event.sent_at and event.attempts == 2
    assert broker.messages == [("matching.events", "load.cancelled", event.payload)]


def test_concurrent_publishers_claim_disjoint_rows(outbox_db):
    from django.db import connections, transaction
    from freight_platform.outbox import enqueue_event, publish_pending

    with transaction.atomic(using=outbox_db):
        for _ in range(110):
            enqueue_event(sample(), "matching.events", using=outbox_db)
    barrier, lock, seen = Barrier(2), Lock(), []

    class Broker:
        def publish(self, exchange, key, payload):
            with lock:
                seen.append(payload["eventId"])

    def run(_):
        try:
            barrier.wait(timeout=20)
            return publish_pending(Broker(), using=outbox_db)
        finally:
            connections[outbox_db].close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(run, range(2))) == 110
    assert len(seen) == len(set(seen)) == 110


def test_crash_after_confirm_can_redeliver_same_event(outbox_db, monkeypatch):
    from django.db import transaction
    from freight_platform.models import OutboxEvent
    from freight_platform.outbox import enqueue_event, publish_pending

    with transaction.atomic(using=outbox_db):
        event = enqueue_event(sample(), "matching.events", using=outbox_db)
    seen = []

    class Broker:
        def publish(self, _exchange, _key, payload):
            seen.append(payload["eventId"])

    original_save = OutboxEvent.save

    def crash(*args, **kwargs):
        raise RuntimeError("crash after confirm")

    monkeypatch.setattr(OutboxEvent, "save", crash)
    with pytest.raises(RuntimeError, match="crash after confirm"):
        publish_pending(Broker(), using=outbox_db)
    monkeypatch.setattr(OutboxEvent, "save", original_save)
    assert publish_pending(Broker(), using=outbox_db) == 1
    assert seen == [str(event.event_id), str(event.event_id)]


def test_confirm_crash_redelivery_consumer_applies_once(outbox_db, monkeypatch):
    import json

    from django.db import connections, transaction
    from freight_platform.consumer import Consumer
    from freight_platform.models import OutboxEvent
    from freight_platform.outbox import enqueue_event, publish_pending

    with connections[outbox_db].cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS crash_effects (id bigserial PRIMARY KEY)")
        cursor.execute("TRUNCATE crash_effects, processed_events")
    with transaction.atomic(using=outbox_db):
        enqueue_event(sample(), "matching.events", using=outbox_db)
    messages = []

    class Broker:
        def publish(self, _exchange, _key, payload):
            messages.append(json.dumps(payload).encode())

    original_save = OutboxEvent.save

    def crash(*args, **kwargs):
        raise RuntimeError("crash after confirm")

    monkeypatch.setattr(OutboxEvent, "save", crash)
    with pytest.raises(RuntimeError):
        publish_pending(Broker(), using=outbox_db)
    monkeypatch.setattr(OutboxEvent, "save", original_save)
    assert publish_pending(Broker(), using=outbox_db) == 1
    assert len(messages) == 2 and messages[0] == messages[1]

    def handler(_event, using):
        with connections[using].cursor() as cursor:
            cursor.execute("INSERT INTO crash_effects DEFAULT VALUES")

    consumer = Consumer("escrow.q.in", handler, using=outbox_db)
    assert [consumer.process(message) for message in messages] == [True, False]
    with connections[outbox_db].cursor() as cursor:
        cursor.execute("SELECT count(*) FROM crash_effects")
        assert cursor.fetchone()[0] == 1
