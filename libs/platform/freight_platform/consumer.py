"""Manual-ack RabbitMQ consumer with transactional deduplication (LLD 3, 8.1)."""

import json
from contextlib import nullcontext
from copy import copy

from django.db import connections, transaction

from freight_platform.events import validate_envelope

QUEUE_BINDINGS = {
    "matching.q.in": (("escrow.events", "escrow.refunded"),),
    "shipment-event.q.in": (
        ("matching.events", "load.matched"),
        ("escrow.events", "escrow.released"),
        ("escrow.events", "escrow.refunded"),
    ),
    "shipment-event.q.projector": (("shipment.events", "shipment.milestone.recorded"),),
    "escrow.q.in": (
        ("matching.events", "load.matched"),
        ("matching.events", "load.cancelled"),
        ("shipment.events", "delivery.*"),
    ),
}
RETRY_TTL_MS = 2000
MAX_ATTEMPTS = 3
PREFETCH = 20


def declare_topology(channel):
    """Declare the LLD topology. Infrastructure may instead load it at broker start."""
    for exchange in ("matching.events", "shipment.events", "escrow.events"):
        channel.exchange_declare(exchange=exchange, exchange_type="topic", durable=True)
    channel.exchange_declare(exchange="dlx.events", exchange_type="direct", durable=True)
    for queue, bindings in QUEUE_BINDINGS.items():
        channel.queue_declare(
            queue=queue,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": "dlx.events",
                "x-dead-letter-routing-key": queue,
            },
        )
        for exchange, routing_key in bindings:
            channel.queue_bind(queue=queue, exchange=exchange, routing_key=routing_key)
        channel.queue_declare(
            queue=queue + ".retry",
            durable=True,
            arguments={
                "x-message-ttl": RETRY_TTL_MS,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": queue,
            },
        )
        channel.queue_declare(queue=queue + ".dlq", durable=True)
        channel.queue_bind(queue=queue + ".dlq", exchange="dlx.events", routing_key=queue)


class Consumer:
    """Subclass or supply a handler. Its writes must use the given database alias."""

    def __init__(self, queue: str, handler, *, using: str = "default", metrics=None):
        if queue not in QUEUE_BINDINGS:
            raise ValueError("Unknown consumer queue")
        self.queue = queue
        self.handler = handler
        self.using = using
        self.metrics = metrics

    def process(self, body: bytes) -> bool:
        event = validate_envelope(json.loads(body))
        # durable=True prevents acknowledging before an enclosing transaction commits.
        with transaction.atomic(using=self.using, durable=True):
            with connections[self.using].cursor() as cursor:
                cursor.execute(
                    "INSERT INTO processed_events (consumer, event_id, processed_at) "
                    "VALUES (%s, %s, CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING RETURNING event_id",
                    [self.queue, event["eventId"]],
                )
                if cursor.fetchone() is None:
                    return False
            timing = self.metrics.time_event(self.queue) if self.metrics else nullcontext()
            with timing:
                self.handler(event, self.using)
        return True

    def on_message(self, channel, method, properties, body):
        """Channel must have publisher confirms enabled for retry/DLQ transfers."""
        try:
            self.process(body)
        except Exception:
            headers = dict(properties.headers or {})
            attempt = headers.get("x-attempt", 0)
            if type(attempt) is not int or not 0 <= attempt < MAX_ATTEMPTS:
                attempt = MAX_ATTEMPTS - 1
            attempt += 1
            headers["x-attempt"] = attempt
            outgoing = copy(properties)
            outgoing.headers = headers
            outgoing.delivery_mode = 2
            destination = self.queue + (".dlq" if attempt >= MAX_ATTEMPTS else ".retry")
            # If this fails, leave the original unacked and let the connection close.
            result = channel.basic_publish(
                exchange="",
                routing_key=destination,
                body=body,
                properties=outgoing,
                mandatory=True,
            )
            if result is False:
                raise RuntimeError("Retry publication was not confirmed") from None
            if self.metrics and attempt < MAX_ATTEMPTS:
                self.metrics.record_retry(self.queue)
        channel.basic_ack(delivery_tag=method.delivery_tag)

    def run(self, connection_parameters):
        """Consume until stopped; connection loss leaves unacked deliveries for redelivery."""
        import pika

        with pika.BlockingConnection(connection_parameters) as connection:
            channel = connection.channel()
            channel.confirm_delivery()
            channel.basic_qos(prefetch_count=PREFETCH)
            channel.basic_consume(
                queue=self.queue, on_message_callback=self.on_message, auto_ack=False
            )
            channel.start_consuming()
