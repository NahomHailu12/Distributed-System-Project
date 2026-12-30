from decimal import Decimal
from uuid import uuid4

import pytest


def _make_load(**overrides):
    from freight_matching.models import Load

    defaults = {
        "shipper_id": uuid4(),
        "origin": "Addis Ababa",
        "destination": "Djibouti",
        "weight_kg": Decimal("1200.50"),
        "price_min_minor": 100_000,
        "price_max_minor": 200_000,
    }
    return Load.objects.create(**(defaults | overrides))


def _make_bid(load, **overrides):
    from freight_matching.models import Bid

    bidder = overrides.pop("bidder_id", uuid4())
    defaults = {
        "load": load,
        "bidder_id": bidder,
        "bidder_role": "TRUCK_OWNER",
        "truck_owner_id": bidder,
        "amount_minor": 150_000,
    }
    return Bid.objects.create(**(defaults | overrides))


@pytest.mark.req("T06")
def test_migrations_shared_tables_and_forward_only(matching_db):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.db import connection

    call_command("platform_migrate", verbosity=0)
    with connection.cursor() as cursor:
        cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        tables = {row[0] for row in cursor.fetchall()}
    expected = {
        "loads",
        "bids",
        "awards",
        "outbox",
        "idempotency_keys",
        "processed_events",
        "audit_log",
    }
    assert expected <= tables
    with pytest.raises(CommandError, match="Forward-only"):
        call_command("migrate", "freight_matching", "zero", interactive=False, verbosity=0)
    with pytest.raises(CommandError, match="Forward-only"):
        call_command("migrate", "freight_platform", "zero", interactive=False, verbosity=0)


@pytest.mark.req("T06")
def test_column_types_indexes_and_no_cross_service_fks(matching_db):
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_name, column_name, data_type, numeric_precision, numeric_scale
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name IN ('loads', 'bids', 'awards')
            """
        )
        rows = cursor.fetchall()
        columns = {(table, col): dtype for table, col, dtype, _, _ in rows}
        numeric = {(table, col): (prec, scale) for table, col, _, prec, scale in rows}
        assert columns[("loads", "id")] == "uuid"
        assert columns[("loads", "weight_kg")] == "numeric"
        assert numeric[("loads", "weight_kg")] == (10, 2)
        assert columns[("loads", "price_min_minor")] == "bigint"
        assert columns[("loads", "price_max_minor")] == "bigint"
        assert columns[("loads", "currency")] == "character"
        assert columns[("loads", "created_at")] == "timestamp with time zone"
        assert columns[("loads", "updated_at")] == "timestamp with time zone"
        assert columns[("bids", "amount_minor")] == "bigint"
        assert columns[("bids", "created_at")] == "timestamp with time zone"
        assert columns[("awards", "amount_minor")] == "bigint"
        assert columns[("awards", "currency")] == "character"
        assert columns[("awards", "awarded_at")] == "timestamp with time zone"

        cursor.execute(
            """
            SELECT indexname, indexdef FROM pg_indexes
            WHERE schemaname = current_schema()
              AND tablename IN ('loads', 'bids')
            """
        )
        indexes = dict(cursor.fetchall())
        assert {
            "loads_open_list_idx",
            "loads_shipper_created_idx",
            "bids_load_amount_idx",
            "bids_bidder_created_idx",
        } <= set(indexes)
        assert "created_at DESC" in indexes["loads_open_list_idx"]
        assert "created_at DESC" in indexes["loads_shipper_created_idx"]
        assert "created_at DESC" in indexes["bids_bidder_created_idx"]

        # Verify only same-service FKs exist (bids.load_id, awards.load_id, awards.bid_id).
        cursor.execute(
            """
            SELECT c.conrelid::regclass::text, a.attname, c.confrelid::regclass::text, c.confdeltype
            FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
            WHERE c.connamespace = current_schema()::regnamespace
              AND c.contype = 'f'
            """
        )
        fks = {(src, col, target): deltype for src, col, target, deltype in cursor.fetchall()}
        assert set(fks) == {
            ("bids", "load_id", "loads"),
            ("awards", "load_id", "loads"),
            ("awards", "bid_id", "bids"),
        }
        assert fks[("bids", "load_id", "loads")] == "r"


@pytest.mark.req("FR-01")
def test_load_constraints_and_defaults(matching_db):
    from django.db import IntegrityError, transaction

    load = _make_load()
    assert (load.currency, load.status, load.version, load.cancel_reason) == (
        "ETB",
        "OPEN",
        0,
        None,
    )
    bad_cases = [
        {"weight_kg": Decimal("0")},
        {"weight_kg": Decimal("-1")},
        {"price_min_minor": 0},
        {"price_max_minor": 50_000},
        {"status": "UNKNOWN"},
        {"cancel_reason": "OTHER"},
    ]
    for case in bad_cases:
        with pytest.raises(IntegrityError), transaction.atomic():
            _make_load(**case)


@pytest.mark.req("FR-03")
def test_bid_constraints_and_on_delete_restrict(matching_db):
    from django.db import IntegrityError, connection, transaction

    load = _make_load()
    bidder = uuid4()
    bid = _make_bid(load, bidder_id=bidder)
    assert bid.status == "PLACED"

    # One bid per bidder per load.
    with pytest.raises(IntegrityError), transaction.atomic():
        _make_bid(load, bidder_id=bidder)

    # Valid broker bid (truck_owner_id != bidder_id).
    _make_bid(load, bidder_id=uuid4(), bidder_role="BROKER", truck_owner_id=uuid4())

    # Invalid broker / truck-owner combinations and enums/amounts.
    other = uuid4()
    bad_cases = [
        {"bidder_id": other, "bidder_role": "TRUCK_OWNER", "truck_owner_id": uuid4()},
        {"bidder_id": other, "bidder_role": "BROKER", "truck_owner_id": other},
        {"amount_minor": 0},
        {"bidder_role": "SHIPPER"},
        {"status": "CANCELLED"},
    ]
    for case in bad_cases:
        with pytest.raises(IntegrityError), transaction.atomic():
            _make_bid(load, **case)

    # Direct SQL delete must fail due to ON DELETE RESTRICT.
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM loads WHERE id = %s", [str(load.id)])


@pytest.mark.req("FR-05")
def test_award_single_winner_constraints(matching_db):
    from django.db import IntegrityError, transaction
    from freight_matching.models import Award

    load = _make_load()
    bid1 = _make_bid(load)
    bid2 = _make_bid(load)
    Award.objects.create(
        load=load,
        bid=bid1,
        shipper_id=load.shipper_id,
        truck_owner_id=bid1.truck_owner_id,
        broker_id=None,
        amount_minor=bid1.amount_minor,
        currency="ETB",
        awarded_by=load.shipper_id,
    )
    # Second award for same load violates UNIQUE(load_id).
    with pytest.raises(IntegrityError), transaction.atomic():
        Award.objects.create(
            load=load,
            bid=bid2,
            shipper_id=load.shipper_id,
            truck_owner_id=bid2.truck_owner_id,
            broker_id=None,
            amount_minor=bid2.amount_minor,
            currency="ETB",
            awarded_by=load.shipper_id,
        )
    # Same bid reused on another load violates UNIQUE(bid_id).
    other_load = _make_load()
    with pytest.raises(IntegrityError), transaction.atomic():
        Award.objects.create(
            load=other_load,
            bid=bid1,
            shipper_id=other_load.shipper_id,
            truck_owner_id=bid1.truck_owner_id,
            broker_id=None,
            amount_minor=bid1.amount_minor,
            currency="ETB",
            awarded_by=other_load.shipper_id,
        )
    # Non-positive award amount violates CHECK.
    with pytest.raises(IntegrityError), transaction.atomic():
        Award.objects.create(
            load=other_load,
            bid=bid2,
            shipper_id=other_load.shipper_id,
            truck_owner_id=bid2.truck_owner_id,
            broker_id=None,
            amount_minor=0,
            currency="ETB",
            awarded_by=other_load.shipper_id,
        )
