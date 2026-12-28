"""Consumer recovery and keyset pagination tests."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from freight_platform.errors import PlatformError
from test_outbox import sample


class Channel:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def basic_publish(self, **kwargs):
        self.calls.append(("publish", kwargs))
        if self.fail:
            raise OSError("broker unavailable")
        return True

    def basic_ack(self, **kwargs):
        self.calls.append(("ack", kwargs))


def properties(attempt=0):
    return SimpleNamespace(headers={"x-attempt": attempt}, delivery_mode=2)


def test_retry_then_dlq_and_no_ack_on_publish_failure():
    from freight_platform.consumer import Consumer

    consumer = Consumer("escrow.q.in", lambda *_: None)
    method = SimpleNamespace(delivery_tag=7)
    for attempt in range(3):
        channel = Channel()
        consumer.on_message(channel, method, properties(attempt), b"invalid json")
        assert [call[0] for call in channel.calls] == ["publish", "ack"]
        sent = channel.calls[0][1]
        assert sent["routing_key"] == "escrow.q.in" + (".dlq" if attempt == 2 else ".retry")
        assert sent["properties"].headers["x-attempt"] == attempt + 1
        assert sent["mandatory"]
    channel = Channel(fail=True)
    with pytest.raises(OSError):
        consumer.on_message(channel, method, properties(), b"invalid")
    assert [call[0] for call in channel.calls] == ["publish"]


def test_consumer_commits_before_ack_and_deduplicates(outbox_pg):
    from django.db import connections
    from freight_platform.consumer import Consumer

    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS consumer_effects (id bigserial PRIMARY KEY)")
        cursor.execute("TRUNCATE consumer_effects, processed_events")
    event = sample()

    def handler(_event, using):
        with connections[using].cursor() as cursor:
            cursor.execute("INSERT INTO consumer_effects DEFAULT VALUES")

    consumer = Consumer("escrow.q.in", handler, using=outbox_pg)
    channel = Channel()
    for _ in range(2):
        consumer.on_message(
            channel, SimpleNamespace(delivery_tag=1), properties(), json.dumps(event).encode()
        )
    assert [call[0] for call in channel.calls] == ["ack", "ack"]
    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("SELECT count(*) FROM consumer_effects")
        assert cursor.fetchone()[0] == 1


def test_consumer_failure_rolls_back_dedup_and_effect(outbox_pg):
    from django.db import connections
    from freight_platform.consumer import Consumer

    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS consumer_effects (id bigserial PRIMARY KEY)")
        cursor.execute("TRUNCATE consumer_effects, processed_events")

    def fail(_event, using):
        with connections[using].cursor() as cursor:
            cursor.execute("INSERT INTO consumer_effects DEFAULT VALUES")
        raise RuntimeError("temporary")

    consumer = Consumer("escrow.q.in", fail, using=outbox_pg)
    with pytest.raises(RuntimeError):
        consumer.process(json.dumps(sample()).encode())
    with connections[outbox_pg].cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM consumer_effects), "
            "(SELECT count(*) FROM processed_events)"
        )
        assert cursor.fetchone() == (0, 0)


def test_concurrent_duplicate_consumers_apply_once(outbox_pg):
    from django.db import connections
    from freight_platform.consumer import Consumer

    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("CREATE TABLE IF NOT EXISTS consumer_effects (id bigserial PRIMARY KEY)")
        cursor.execute("TRUNCATE consumer_effects, processed_events")
    body = json.dumps(sample()).encode()
    barrier = Barrier(20)

    def handler(_event, using):
        with connections[using].cursor() as cursor:
            cursor.execute("INSERT INTO consumer_effects DEFAULT VALUES")

    def consume(_):
        try:
            barrier.wait(timeout=20)
            return Consumer("escrow.q.in", handler, using=outbox_pg).process(body)
        finally:
            connections[outbox_pg].close()

    with ThreadPoolExecutor(max_workers=20) as pool:
        assert sum(pool.map(consume, range(20))) == 1
    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("SELECT count(*) FROM consumer_effects")
        assert cursor.fetchone()[0] == 1


def test_keyset_ties_and_insertions(outbox_pg):
    from django.db import transaction
    from freight_platform.models import OutboxEvent
    from freight_platform.outbox import enqueue_event
    from freight_platform.pagination import paginate

    OutboxEvent.objects.using(outbox_pg).all().delete()
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    with transaction.atomic(using=outbox_pg):
        for _ in range(5):
            enqueue_event(sample(), "matching.events", using=outbox_pg)
        OutboxEvent.objects.using(outbox_pg).update(created_at=stamp)
    qs = OutboxEvent.objects.using(outbox_pg).all()
    first = paginate(qs, limit=2, serialize=lambda row: row.pk)
    with transaction.atomic(using=outbox_pg):
        new = enqueue_event(sample(), "matching.events", using=outbox_pg)
        OutboxEvent.objects.using(outbox_pg).filter(pk=new.pk).update(
            created_at=stamp + timedelta(seconds=1)
        )
    second = paginate(qs, limit=2, cursor=first["nextCursor"], serialize=lambda row: row.pk)
    last = paginate(qs, limit=2, cursor=second["nextCursor"], serialize=lambda row: row.pk)
    ids = first["items"] + second["items"] + last["items"]
    assert len(ids) == len(set(ids)) == 5 and new.pk not in ids
    assert last["nextCursor"] is None
    assert paginate(qs.none()) == {"items": [], "nextCursor": None}


@pytest.mark.parametrize("cursor", ["!", "", "e30", "a" * 513, "WzEsMl0"])
def test_invalid_cursor(cursor):
    from django.db.models import BigAutoField
    from freight_platform.pagination import decode_cursor

    with pytest.raises(PlatformError) as exc:
        decode_cursor(cursor, BigAutoField(primary_key=True))
    assert exc.value.status_code == 400
