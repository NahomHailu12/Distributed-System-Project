"""Version 1 event envelopes, shared by producers and consumers (LLD 8.1)."""

import re
from datetime import UTC, datetime
from uuid import UUID, uuid4

from freight_platform.correlation import get_correlation_id

_TYPE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\Z")
EVENT_TYPES = frozenset(
    {
        "load.matched",
        "load.cancelled",
        "shipment.milestone.recorded",
        "delivery.confirmed",
        "delivery.disputed",
        "delivery.failed",
        "escrow.released",
        "escrow.refunded",
        "reconciliation.mismatch",
    }
)
EVENT_EXCHANGES = {
    "load.matched": "matching.events",
    "load.cancelled": "matching.events",
    "shipment.milestone.recorded": "shipment.events",
    "delivery.confirmed": "shipment.events",
    "delivery.disputed": "shipment.events",
    "delivery.failed": "shipment.events",
    "escrow.released": "escrow.events",
    "escrow.refunded": "escrow.events",
    "reconciliation.mismatch": "escrow.events",
}
_DATA_FIELDS = {
    "load.matched": {"loadId", "awardId", "bidId", "shipperId", "truckOwnerId", "brokerId"},
    "load.cancelled": {"loadId", "shipperId", "reason"},
    "shipment.milestone.recorded": {
        "shipmentId",
        "loadId",
        "eventId",
        "stream",
        "sequenceNo",
        "type",
        "occurredAt",
    },
    "delivery.confirmed": {"shipmentId", "loadId", "awardId", "confirmedBy", "confirmedAt"},
    "delivery.disputed": {"shipmentId", "loadId", "awardId", "openedBy", "reason"},
    "delivery.failed": {"shipmentId", "loadId", "awardId", "reason"},
    "escrow.released": {
        "loadId",
        "settlementId",
        "holdId",
        "paidOwnerMinor",
        "paidBrokerMinor",
        "remainderMinor",
    },
    "escrow.refunded": {"loadId", "holdId", "reason", "amountMinor"},
    "reconciliation.mismatch": {"mismatchId", "kind", "settlementId"},
}

_ENUMS = {
    ("load.cancelled", "reason"): {"SHIPPER", "HOLD_EXPIRED"},
    ("delivery.confirmed", "confirmedBy"): {"SHIPPER", "TIMEOUT"},
    ("delivery.failed", "reason"): {"NO_SHOW", "CANCELLED", "SLA_EXPIRED"},
    ("escrow.refunded", "reason"): {
        "LOAD_CANCELLED",
        "HOLD_EXPIRED",
        "DELIVERY_FAILED",
        "MANUAL_REFUND",
    },
    ("reconciliation.mismatch", "kind"): {
        "UNBALANCED_TXN",
        "BALANCE_DRIFT",
        "STATE_WITHOUT_ENTRIES",
        "ENTRIES_WITHOUT_STATE",
        "EVENT_NOT_PUBLISHED",
        "HOLD_MISSING_AT_MATCH",
        "CONFLICTING_DECISION",
    },
    ("shipment.milestone.recorded", "stream"): {"TRANSPORT", "CUSTOMS"},
    ("shipment.milestone.recorded", "type"): {
        "LOADED",
        "CHECKPOINT",
        "ARRIVED",
        "DELIVERED",
        "CUSTOMS_CLEARED",
        "CUSTOMS_HOLD",
    },
}
_IDS = {
    "loadId",
    "awardId",
    "bidId",
    "shipperId",
    "truckOwnerId",
    "brokerId",
    "shipmentId",
    "eventId",
    "openedBy",
    "settlementId",
    "holdId",
    "mismatchId",
}
_NULLABLE_IDS = {("load.matched", "brokerId"), ("reconciliation.mismatch", "settlementId")}
_AMOUNTS = {"paidOwnerMinor", "paidBrokerMinor", "remainderMinor", "amountMinor"}
_CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:password|passwd|secret|token|api[_-]?key|authorization)\s*[:=]"
    r"|\bbearer\s+\S+|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)"
)


def _validate_data(event_type, data):
    for field, value in data.items():
        enum = _ENUMS.get((event_type, field))
        if enum is not None:
            if not isinstance(value, str) or value not in enum:
                raise ValueError("Invalid event enum")
        elif field in _IDS:
            if value is None and (event_type, field) in _NULLABLE_IDS:
                continue
            try:
                if not isinstance(value, str):
                    raise ValueError
                UUID(value)
            except (ValueError, AttributeError):
                raise ValueError("Invalid event identifier") from None
        elif field in _AMOUNTS:
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                raise ValueError("Invalid event amount")
            if field == "amountMinor" and value == 0:
                raise ValueError("Invalid event amount")
        elif field == "sequenceNo":
            if type(value) is not int or not 1 <= value <= 2**31 - 1:
                raise ValueError("Invalid event sequence")
        elif field == "occurredAt" or field == "confirmedAt":
            try:
                stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if stamp.utcoffset() != UTC.utcoffset(stamp):
                    raise ValueError
            except (ValueError, TypeError, AttributeError):
                raise ValueError("Invalid event timestamp") from None
        elif field == "reason":
            # Dispute reasons are free text in the LLD. Reject obvious credentials;
            # producers must also avoid including secrets in free text.
            if not isinstance(value, str) or not value.strip() or _CREDENTIAL.search(value):
                raise ValueError("Invalid event reason")
        else:
            raise ValueError("Unknown event data field")
    if event_type == "shipment.milestone.recorded":
        customs = data["type"] in {"CUSTOMS_CLEARED", "CUSTOMS_HOLD"}
        if customs != (data["stream"] == "CUSTOMS"):
            raise ValueError("Event type does not match stream")


def validate_envelope(event: dict) -> dict:
    """Validate the common envelope without logging its contents."""
    if not isinstance(event, dict) or set(event) != {
        "eventId",
        "type",
        "version",
        "occurredAt",
        "correlationId",
        "producer",
        "data",
    }:
        raise ValueError("Invalid event envelope fields")
    try:
        if not isinstance(event["eventId"], str):
            raise ValueError
        UUID(event["eventId"])
        occurred = datetime.fromisoformat(event["occurredAt"].replace("Z", "+00:00"))
        if occurred.utcoffset() != UTC.utcoffset(occurred):
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Invalid event ID or UTC timestamp") from exc
    if (
        not isinstance(event["type"], str)
        or not _TYPE.fullmatch(event["type"])
        or event["type"] not in EVENT_TYPES
        or type(event["version"]) is not int
        or event["version"] != 1
        or not isinstance(event["correlationId"], str)
        or not 1 <= len(event["correlationId"]) <= 128
        or not event["correlationId"].isascii()
        or not event["correlationId"].isprintable()
        or _CREDENTIAL.search(event["correlationId"])
        or not isinstance(event["producer"], str)
        or not event["producer"]
        or not event["producer"].isprintable()
        or _CREDENTIAL.search(event["producer"])
        or not isinstance(event["data"], dict)
    ):
        raise ValueError("Invalid event envelope values")
    if set(event["data"]) != _DATA_FIELDS[event["type"]]:
        raise ValueError("Invalid event data fields")
    _validate_data(event["type"], event["data"])
    return event


def make_envelope(
    event_type: str,
    producer: str,
    data: dict,
    *,
    event_id: UUID | None = None,
    correlation_id: str | None = None,
    occurred_at: datetime | None = None,
) -> dict:
    """Create an envelope. Supply a deterministic ID for repeatable timer events."""
    timestamp = occurred_at or datetime.now(UTC)
    if timestamp.tzinfo is None:
        raise ValueError("Event timestamp must be timezone-aware")
    return validate_envelope(
        {
            "eventId": str(event_id or uuid4()),
            "type": event_type,
            "version": 1,
            "occurredAt": timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "correlationId": correlation_id or get_correlation_id() or str(uuid4()),
            "producer": producer,
            "data": data,
        }
    )
