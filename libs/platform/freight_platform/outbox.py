"""Transactional outbox and confirmed AMQP publication (LLD 3, 8.1)."""

import logging
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock
from time import monotonic, sleep

from django.db import connections, transaction
from django.utils import timezone

from freight_platform.events import EVENT_EXCHANGES, make_envelope, validate_envelope
from freight_platform.models import OutboxEvent

logger = logging.getLogger(__name__)
POLL_SECONDS = 0.2
BATCH_SIZE = 100
# Process-local suppression bounds broker calls and log volume. Restarts reset it.
_retry_deadlines = OrderedDict()
_retry_lock = Lock()
_RETRY_CACHE_SIZE = 4096


def _deferred(key):
    with _retry_lock:
        return _retry_deadlines.get(key, 0) > monotonic()


def _defer(key, attempts):
    delay = min(60, 2 ** min(max(attempts - 1, 0), 6))
    with _retry_lock:
        _retry_deadlines[key] = monotonic() + delay
        _retry_deadlines.move_to_end(key)
        while len(_retry_deadlines) > _RETRY_CACHE_SIZE:
            _retry_deadlines.popitem(last=False)


def _forget(key):
    with _retry_lock:
        _retry_deadlines.pop(key, None)


class UnroutablePublication(Exception):
    """The broker confirmed that a mandatory publication had no route."""


def enqueue_event(event: dict, exchange: str, *, using: str = "default") -> OutboxEvent:
    """Insert alongside business writes. Calling outside a transaction is an error."""
    if not connections[using].in_atomic_block:
        raise RuntimeError("Outbox insertion requires a business transaction")
    validate_envelope(event)
    if exchange != EVENT_EXCHANGES[event["type"]]:
        raise ValueError("Exchange does not match the event type")
    return OutboxEvent.objects.using(using).create(
        event_id=event["eventId"], exchange=exchange, routing_key=event["type"], payload=event
    )


def emit_event(
    event_type: str,
    producer: str,
    data: dict,
    exchange: str,
    *,
    using: str = "default",
    **envelope_options,
) -> OutboxEvent:
    return enqueue_event(
        make_envelope(event_type, producer, data, **envelope_options), exchange, using=using
    )


class ConfirmedPublisher:
    """Pika blocking connection with mandatory routing and publisher confirms."""

    def __init__(self, connection_parameters):
        self.parameters = connection_parameters
        self.connection = None
        self.channel = None

    def close(self):
        if self.connection is not None and self.connection.is_open:
            self.connection.close()
        self.connection = self.channel = None

    def publish(self, exchange: str, routing_key: str, event: dict) -> None:
        import json

        import pika

        try:
            if self.connection is None or not self.connection.is_open:
                self.connection = pika.BlockingConnection(self.parameters)
                self.channel = self.connection.channel()
                self.channel.confirm_delivery()
            result = self.channel.basic_publish(
                exchange=exchange,
                routing_key=routing_key,
                body=json.dumps(event, separators=(",", ":")).encode(),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=2,
                    message_id=event["eventId"],
                    correlation_id=event["correlationId"],
                ),
                mandatory=True,
            )
            if result is False:
                raise RuntimeError("Broker did not confirm publication")
        except pika.exceptions.UnroutableError as exc:
            raise UnroutablePublication from exc
        except Exception:
            self.close()
            raise


def publish_pending(publisher, *, using: str = "default") -> int:
    """Publish in ID order, retaining unroutable rows for later retries."""
    sent = 0
    last_id = 0
    while sent < BATCH_SIZE:
        # Release locks after each page, including pages containing only unroutable rows.
        with transaction.atomic(using=using, durable=True):
            rows = list(
                OutboxEvent.objects.using(using)
                .select_for_update(skip_locked=True)
                .filter(sent_at__isnull=True, id__gt=last_id)
                .order_by("id")[: BATCH_SIZE - sent]
            )
            if not rows:
                return sent
            for row in rows:
                last_id = row.id
                retry_key = (using, row.id)
                if _deferred(retry_key):
                    continue
                row.attempts += 1
                try:
                    publisher.publish(row.exchange, row.routing_key, row.payload)
                except UnroutablePublication:
                    row.save(using=using, update_fields=["attempts"])
                    _defer(retry_key, row.attempts)
                    logger.warning(
                        "Outbox event has no route",
                        extra={"outbox_id": row.id, "failure_category": "unroutable"},
                    )
                    continue
                except Exception:
                    row.save(using=using, update_fields=["attempts"])
                    _defer(retry_key, row.attempts)
                    logger.warning(
                        "Outbox publication failed",
                        extra={"outbox_id": row.id, "failure_category": "publication_failed"},
                    )
                    return sent
                _forget(retry_key)
                row.sent_at = timezone.now()
                row.save(using=using, update_fields=["attempts", "sent_at"])
                sent += 1
    return sent


def run_publisher(
    publisher, *, using: str = "default", stopped: Callable[[], bool] = lambda: False
):
    """Poll every 200 ms until shutdown. The caller owns the publisher connection."""
    try:
        while not stopped():
            publish_pending(publisher, using=using)
            sleep(POLL_SECONDS)
    finally:
        publisher.close()
