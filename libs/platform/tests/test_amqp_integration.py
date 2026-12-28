"""Opt-in RabbitMQ tests. Use only a dedicated, empty freight-test-* vhost."""

import json
import os
import time
from urllib.parse import unquote, urlsplit

import pytest
from test_outbox import sample


def test_rabbit_confirm_retry_and_dlq(outbox_pg):
    url = os.getenv("FREIGHT_TEST_AMQP_URL")
    if not url:
        pytest.skip("Set FREIGHT_TEST_AMQP_URL to a disposable RabbitMQ 3.13 vhost")
    if not unquote(urlsplit(url).path.lstrip("/")).startswith("freight-test-"):
        pytest.fail("AMQP integration requires a dedicated freight-test-* vhost")
    pika = pytest.importorskip("pika")
    from django.db import transaction
    from freight_platform.consumer import QUEUE_BINDINGS, Consumer, declare_topology
    from freight_platform.outbox import ConfirmedPublisher, enqueue_event, publish_pending

    params = pika.URLParameters(url)
    connection = pika.BlockingConnection(params)
    channel = connection.channel()
    publisher = ConfirmedPublisher(params)
    try:
        declare_topology(channel)
        channel.confirm_delivery()
        with transaction.atomic(using=outbox_pg):
            enqueue_event(sample(), "matching.events", using=outbox_pg)
        assert publish_pending(publisher, using=outbox_pg) == 1

        def fail(*_):
            raise RuntimeError("temporary")

        consumer = Consumer("escrow.q.in", fail, using=outbox_pg)
        for _attempt in range(3):
            deadline = time.monotonic() + 10
            while True:
                method, props, body = channel.basic_get("escrow.q.in", auto_ack=False)
                if method is not None:
                    break
                if time.monotonic() >= deadline:
                    pytest.fail("Timed out waiting for retry")
                connection.sleep(0.1)
            assert json.loads(body)["type"] == "load.cancelled"
            consumer.on_message(channel, method, props, body)
        method, props, _ = channel.basic_get("escrow.q.in.dlq", auto_ack=True)
        assert method is not None and props.headers["x-attempt"] == 3
    finally:
        publisher.close()
        if channel.is_open:
            for queue in QUEUE_BINDINGS:
                for suffix in ("", ".retry", ".dlq"):
                    channel.queue_delete(queue=queue + suffix)
            for exchange in ("matching.events", "shipment.events", "escrow.events", "dlx.events"):
                channel.exchange_delete(exchange=exchange)
        connection.close()
