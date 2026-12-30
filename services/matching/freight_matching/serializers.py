"""Serialization and strict request parsing for Matching endpoints (LLD §5.2)."""

from datetime import UTC
from decimal import Decimal, InvalidOperation
from uuid import UUID

from freight_platform.errors import PlatformError

_MAX_TEXT = 200
_MAX_BIGINT = 9_223_372_036_854_775_807
_MAX_WEIGHT = Decimal("99999999.99")


def _iso(dt):
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def serialize_load(load, *, include_private=False):
    data = {
        "id": str(load.id),
        "origin": load.origin,
        "destination": load.destination,
        "weightKg": f"{load.weight_kg:.2f}",
        "priceMinMinor": load.price_min_minor,
        "priceMaxMinor": load.price_max_minor,
        "currency": load.currency,
        "status": load.status,
        "version": load.version,
        "createdAt": _iso(load.created_at),
        "updatedAt": _iso(load.updated_at),
    }
    if include_private:
        data["shipperId"] = str(load.shipper_id)
        data["cancelReason"] = load.cancel_reason
    return data


def serialize_bid(bid):
    return {
        "id": str(bid.id),
        "loadId": str(bid.load_id),
        "bidderId": str(bid.bidder_id),
        "bidderRole": bid.bidder_role,
        "truckOwnerId": str(bid.truck_owner_id),
        "amountMinor": bid.amount_minor,
        "status": bid.status,
        "createdAt": _iso(bid.created_at),
    }


def serialize_award(award):
    return {
        "id": str(award.id),
        "loadId": str(award.load_id),
        "bidId": str(award.bid_id),
        "shipperId": str(award.shipper_id),
        "truckOwnerId": str(award.truck_owner_id),
        "brokerId": str(award.broker_id) if award.broker_id is not None else None,
        "amountMinor": award.amount_minor,
        "currency": award.currency,
        "awardedBy": str(award.awarded_by),
        "awardedAt": _iso(award.awarded_at),
    }


def _require_dict(data):
    if not isinstance(data, dict):
        raise PlatformError("VALIDATION_ERROR", "JSON object body is required", 422)
    return data


def _require_text(data, key):
    value = data.get(key)
    if not isinstance(value, str):
        raise PlatformError("VALIDATION_ERROR", f"{key} must be a string", 422)
    value = value.strip()
    if not value or len(value) > _MAX_TEXT:
        raise PlatformError(
            "VALIDATION_ERROR", f"{key} must be between 1 and {_MAX_TEXT} characters", 422
        )
    return value


def _require_positive_int(data, key):
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlatformError("VALIDATION_ERROR", f"{key} must be a positive integer", 422)
    if value <= 0 or value > _MAX_BIGINT:
        raise PlatformError("VALIDATION_ERROR", f"{key} is out of range", 422)
    return value


def parse_create_load(raw):
    data = _require_dict(raw)
    origin = _require_text(data, "origin")
    destination = _require_text(data, "destination")
    raw_weight = data.get("weightKg")
    if isinstance(raw_weight, bool) or raw_weight is None:
        raise PlatformError("VALIDATION_ERROR", "weightKg must be a positive number", 422)
    if not isinstance(raw_weight, int | float | str):
        raise PlatformError("VALIDATION_ERROR", "weightKg must be a positive number", 422)
    try:
        weight = Decimal(str(raw_weight))
    except InvalidOperation:
        raise PlatformError("VALIDATION_ERROR", "weightKg must be a valid decimal", 422) from None
    if not weight.is_finite() or weight <= 0 or weight > _MAX_WEIGHT:
        raise PlatformError("VALIDATION_ERROR", "weightKg is out of range", 422)
    exponent = weight.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -2:
        raise PlatformError("VALIDATION_ERROR", "weightKg supports at most 2 decimal places", 422)
    weight = weight.quantize(Decimal("0.01"))
    if weight <= 0:
        raise PlatformError("VALIDATION_ERROR", "weightKg must be greater than zero", 422)
    price_min = _require_positive_int(data, "priceMinMinor")
    price_max = _require_positive_int(data, "priceMaxMinor")
    if price_max < price_min:
        raise PlatformError("VALIDATION_ERROR", "priceMaxMinor must be at least priceMinMinor", 422)
    return {
        "origin": origin,
        "destination": destination,
        "weight_kg": weight,
        "price_min_minor": price_min,
        "price_max_minor": price_max,
    }


def parse_create_bid(raw, role, bidder_id):
    data = _require_dict(raw)
    amount = _require_positive_int(data, "amountMinor")
    on_behalf = data.get("onBehalfOfTruckOwnerId")
    if role == "TRUCK_OWNER":
        if "onBehalfOfTruckOwnerId" in data:
            raise PlatformError(
                "VALIDATION_ERROR",
                "onBehalfOfTruckOwnerId is forbidden for truck owners",
                422,
            )
        truck_owner_id = bidder_id
    elif role == "BROKER":
        if not isinstance(on_behalf, str) or not on_behalf.strip():
            raise PlatformError(
                "VALIDATION_ERROR",
                "onBehalfOfTruckOwnerId is required for brokers",
                422,
            )
        try:
            truck_owner_id = UUID(on_behalf)
        except ValueError:
            raise PlatformError(
                "VALIDATION_ERROR", "onBehalfOfTruckOwnerId must be a valid UUID", 422
            ) from None
        if truck_owner_id == bidder_id:
            raise PlatformError(
                "VALIDATION_ERROR",
                "Brokers cannot bid on behalf of themselves",
                422,
            )
    else:
        raise PlatformError("PERMISSION_DENIED", "Permission denied", 403)
    return {
        "amount_minor": amount,
        "truck_owner_id": truck_owner_id,
    }
