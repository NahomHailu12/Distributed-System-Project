"""Unit tests for Matching config, principals, parsers, and serializers (no DB needed)."""

import io
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.core.exceptions import ImproperlyConfigured
from freight_matching import config
from freight_matching.principals import principal_from_claims
from freight_matching.serializers import parse_create_bid, parse_create_load
from freight_platform.errors import PlatformError


@pytest.mark.req("FR-17")
def test_principal_accepts_user_roles_and_rejects_service():
    user_id = uuid4()
    principal = principal_from_claims({"sub": str(user_id), "roles": ["SHIPPER"]})
    assert principal.pk == user_id
    assert principal.role == "SHIPPER"
    assert principal.is_authenticated is True

    for bad_claims in (
        {"sub": str(user_id), "roles": ["SERVICE"]},
        {"sub": str(user_id), "roles": []},
        {"sub": str(user_id), "roles": ["SHIPPER", "ADMIN"]},
        {"sub": "not-a-uuid", "roles": ["SHIPPER"]},
        {"sub": str(user_id), "roles": ["UNKNOWN"]},
    ):
        with pytest.raises(PlatformError) as exc:
            principal_from_claims(bad_claims)
        assert exc.value.status_code == 401


@pytest.mark.req("FR-01")
def test_parse_create_load_validation():
    parsed = parse_create_load(
        {
            "origin": " Addis ",
            "destination": "Djibouti",
            "weightKg": "1250.5",
            "priceMinMinor": 1000,
            "priceMaxMinor": 2000,
        }
    )
    assert parsed == {
        "origin": "Addis",
        "destination": "Djibouti",
        "weight_kg": Decimal("1250.50"),
        "price_min_minor": 1000,
        "price_max_minor": 2000,
    }
    assert parse_create_load(
        {
            "origin": "Addis",
            "destination": "Djibouti",
            "weightKg": "10.500",
            "priceMinMinor": 100,
            "priceMaxMinor": 200,
        }
    )["weight_kg"] == Decimal("10.50")
    for bad in (
        {"origin": "", "destination": "B", "weightKg": 1, "priceMinMinor": 1, "priceMaxMinor": 2},
        {"origin": "A", "destination": "B", "weightKg": 0, "priceMinMinor": 1, "priceMaxMinor": 2},
        {
            "origin": "A",
            "destination": "B",
            "weightKg": "10.123",
            "priceMinMinor": 1,
            "priceMaxMinor": 2,
        },
        {
            "origin": "A",
            "destination": "B",
            "weightKg": "0.001",
            "priceMinMinor": 1,
            "priceMaxMinor": 2,
        },
        {
            "origin": "A",
            "destination": "B",
            "weightKg": True,
            "priceMinMinor": 1,
            "priceMaxMinor": 2,
        },
        {
            "origin": "A",
            "destination": "B",
            "weightKg": 10,
            "priceMinMinor": 200,
            "priceMaxMinor": 100,
        },
        {
            "origin": "A",
            "destination": "B",
            "weightKg": 10,
            "priceMinMinor": True,
            "priceMaxMinor": 100,
        },
        [],
    ):
        with pytest.raises(PlatformError) as exc:
            parse_create_load(bad)
        assert exc.value.status_code == 422


@pytest.mark.req("FR-03")
def test_parse_create_bid_broker_and_owner_rules():
    bidder = uuid4()
    owner = uuid4()

    assert parse_create_bid({"amountMinor": 1500}, "TRUCK_OWNER", bidder) == {
        "amount_minor": 1500,
        "truck_owner_id": bidder,
    }
    for forbidden in (str(owner), None):
        with pytest.raises(PlatformError) as exc:
            parse_create_bid(
                {"amountMinor": 1500, "onBehalfOfTruckOwnerId": forbidden},
                "TRUCK_OWNER",
                bidder,
            )
        assert exc.value.status_code == 422

    assert parse_create_bid(
        {"amountMinor": 1500, "onBehalfOfTruckOwnerId": str(owner)},
        "BROKER",
        bidder,
    ) == {"amount_minor": 1500, "truck_owner_id": owner}
    for bad in (
        {"amountMinor": 1500},
        {"amountMinor": 1500, "onBehalfOfTruckOwnerId": str(bidder)},
        {"amountMinor": 1500, "onBehalfOfTruckOwnerId": "not-uuid"},
    ):
        with pytest.raises(PlatformError) as exc:
            parse_create_bid(bad, "BROKER", bidder)
        assert exc.value.status_code == 422


@pytest.mark.req("T06")
def test_json_parser_size_limit_and_invalid_json():
    from django.conf import settings

    if not settings.configured:
        settings.configure(SECRET_KEY="test-only", REST_FRAMEWORK={})
    from freight_matching.parsers import MatchingJSONParser

    parser = MatchingJSONParser()
    stream = io.BytesIO(b'{"a":1}')
    assert parser.parse(stream, parser_context={"encoding": "utf-8"}) == {"a": 1}

    with pytest.raises(PlatformError) as exc:
        parser.parse(io.BytesIO(b"x" * 65537), parser_context={"encoding": "utf-8"})
    assert exc.value.status_code == 413

    with pytest.raises(PlatformError) as exc:
        parser.parse(io.BytesIO(b"{bad"), parser_context={"encoding": "utf-8"})
    assert exc.value.status_code == 400


@pytest.mark.req("T06")
def test_config_port_and_required(monkeypatch):
    monkeypatch.setenv("MATCHING_DB_PORT", "5432")
    assert config.database_port() == 5432
    monkeypatch.setenv("MATCHING_DB_PORT", "5432 ")
    assert config.database_port() == 5432
    for bad in ("0", "65536", "abc"):
        monkeypatch.setenv("MATCHING_DB_PORT", bad)
        with pytest.raises(ImproperlyConfigured):
            config.database_port()
    monkeypatch.delenv("MATCHING_MISSING", raising=False)
    with pytest.raises(ImproperlyConfigured):
        config.required("MATCHING_MISSING")

    monkeypatch.delenv("POLICY_CACHE_ENABLED", raising=False)
    assert config.cache_enabled() is True
    monkeypatch.setenv("POLICY_CACHE_ENABLED", "false")
    assert config.cache_enabled() is False
    monkeypatch.setenv("POLICY_CACHE_ENABLED", "yes")
    with pytest.raises(ImproperlyConfigured):
        config.cache_enabled()

    monkeypatch.delenv("INFRA_REDIS_PORT", raising=False)
    assert config.optional_port("INFRA_REDIS_PORT", 6379) == 6379
    monkeypatch.setenv("INFRA_REDIS_PORT", "6380")
    assert config.optional_port("INFRA_REDIS_PORT", 6379) == 6380
    monkeypatch.setenv("MATCHING_CACHE_TTL_SECONDS", "0")
    with pytest.raises(ImproperlyConfigured):
        config.optional_positive_int("MATCHING_CACHE_TTL_SECONDS", 5)


@pytest.mark.req("FR-02")
def test_serialize_load_public_vs_private():
    from datetime import UTC, datetime

    from freight_matching.serializers import serialize_load

    now = datetime.now(UTC)
    load = SimpleNamespace(
        id=uuid4(),
        shipper_id=uuid4(),
        origin="Addis",
        destination="Djibouti",
        weight_kg=Decimal("100.00"),
        price_min_minor=100,
        price_max_minor=200,
        currency="ETB",
        status="OPEN",
        cancel_reason=None,
        version=0,
        created_at=now,
        updated_at=now,
    )
    public = serialize_load(load, include_private=False)
    assert "shipperId" not in public and "cancelReason" not in public
    private = serialize_load(load, include_private=True)
    assert private["shipperId"] == str(load.shipper_id)
