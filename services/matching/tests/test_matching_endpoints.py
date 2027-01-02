"""PostgreSQL-backed endpoint tests for M1-M3, M5-M7, and M9 (LLD v0.2 §5.2–5.3)."""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

LOADS = "/api/v1/loads"


class _StaticKeys:
    def __init__(self, public_key, kid):
        self._public_key = public_key
        self._kid = kid

    def key(self, kid):
        from freight_platform.errors import PlatformError

        if kid != self._kid:
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        return self._public_key


@pytest.fixture(scope="module")
def jwt_env():
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from freight_platform.jwt import TokenVerifier

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "matching-test-kid"
    verifier = TokenVerifier(_StaticKeys(private.public_key(), kid), audience="freight-api")

    def mint(role, user_id=None, audience="freight-api"):
        now = datetime.now(UTC)
        sub = str(user_id or uuid4())
        token = jwt.encode(
            {
                "iss": "freight-auth",
                "aud": audience,
                "sub": sub,
                "roles": [role],
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=15)).timestamp()),
                "jti": str(uuid4()),
            },
            private,
            algorithm="RS256",
            headers={"kid": kid},
        )
        return sub, {"HTTP_AUTHORIZATION": f"Bearer {token}"}

    return verifier, mint


@pytest.fixture
def api_client(matching_db, jwt_env):
    from django.test import Client, override_settings

    verifier, mint = jwt_env
    with override_settings(FREIGHT_TOKEN_VERIFIER=verifier):
        yield Client(), mint


def _post(client, path, body, auth, key=None):
    headers = dict(auth)
    if key is not None:
        headers["HTTP_IDEMPOTENCY_KEY"] = key
    return client.post(path, data=json.dumps(body), content_type="application/json", **headers)


@pytest.mark.req("FR-01", "FR-02")
def test_m1_m2_m3_lifecycle_and_privacy(api_client):
    from django.db import connection
    from freight_matching.models import Load

    client, mint = api_client
    shipper_id, shipper = mint("SHIPPER")
    _, owner = mint("TRUCK_OWNER")
    _, customs = mint("CUSTOMS_AGENT")

    # Customs cannot read loads; owner cannot create loads.
    assert client.get(LOADS, **customs).status_code == 403
    assert _post(client, LOADS, {}, owner, key=f"idem-{uuid4().hex[:12]}").status_code == 403

    key = f"load-{uuid4().hex[:12]}"
    body = {
        "origin": "Addis Ababa",
        "destination": "Djibouti",
        "weightKg": "500.25",
        "priceMinMinor": 100_000,
        "priceMaxMinor": 250_000,
    }
    res = _post(client, LOADS, body, shipper, key=key)
    assert res.status_code == 201
    created = res.json()
    assert created["status"] == "OPEN" and created["shipperId"] == shipper_id

    # Idempotent replay returns the same body without creating another load.
    replay = _post(client, LOADS, body, shipper, key=key)
    assert replay.status_code == 201 and replay.json() == created
    assert Load.objects.filter(shipper_id=shipper_id).count() == 1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT outcome, count(*) FROM audit_log "
            "WHERE action='LOAD_CREATE' AND resource_id=%s GROUP BY outcome",
            [created["id"]],
        )
        counts = dict(cursor.fetchall())
    assert counts == {"SUCCESS": 1, "REPLAY": 1}

    # Public list omits shipperId; mine=true includes it.
    pub = client.get(LOADS, **owner)
    assert pub.status_code == 200
    item = next(x for x in pub.json()["items"] if x["id"] == created["id"])
    assert "shipperId" not in item

    mine = client.get(f"{LOADS}?mine=true", **shipper)
    assert mine.status_code == 200
    assert any(x["shipperId"] == shipper_id for x in mine.json()["items"])
    assert client.get(f"{LOADS}?mine=true", **owner).status_code == 403

    # M3 owner vs non-owner projection.
    assert "shipperId" in client.get(f"{LOADS}/{created['id']}", **shipper).json()
    assert "shipperId" not in client.get(f"{LOADS}/{created['id']}", **owner).json()


@pytest.mark.req("FR-03", "FR-04")
def test_m5_m6_m7_bidding_and_row_isolation(api_client):
    from freight_matching.models import Load

    client, mint = api_client
    shipper_id, shipper = mint("SHIPPER")
    _, other_shipper = mint("SHIPPER")
    owner1_id, owner1 = mint("TRUCK_OWNER")
    owner2_id, owner2 = mint("TRUCK_OWNER")
    broker_id, broker = mint("BROKER")
    delegated_owner = str(uuid4())

    load = _post(
        client,
        LOADS,
        {
            "origin": "Adama",
            "destination": "Modjo",
            "weightKg": 200,
            "priceMinMinor": 50_000,
            "priceMaxMinor": 100_000,
        },
        shipper,
        key=f"l-{uuid4().hex[:12]}",
    ).json()
    bids_url = f"{LOADS}/{load['id']}/bids"

    # Out-of-range amount rejected with 422.
    assert (
        _post(
            client, bids_url, {"amountMinor": 49_999}, owner1, key=f"b-{uuid4().hex[:12]}"
        ).status_code
        == 422
    )

    # Valid owner bid and duplicate rejection (409 BID_EXISTS).
    bid1 = _post(client, bids_url, {"amountMinor": 75_000}, owner1, key=f"b-{uuid4().hex[:12]}")
    assert bid1.status_code == 201
    bid1_id = bid1.json()["id"]
    dup = _post(client, bids_url, {"amountMinor": 80_000}, owner1, key=f"b-{uuid4().hex[:12]}")
    assert dup.status_code == 409 and dup.json()["error"] == "BID_EXISTS"

    # Valid broker bid.
    bid2 = _post(
        client,
        bids_url,
        {"amountMinor": 90_000, "onBehalfOfTruckOwnerId": delegated_owner},
        broker,
        key=f"b-{uuid4().hex[:12]}",
    )
    assert bid2.status_code == 201 and bid2.json()["truckOwnerId"] == delegated_owner

    # M6: shipper owner sees all; bidders see own only; non-owner shipper denied.
    assert len(client.get(bids_url, **shipper).json()["items"]) == 2
    assert [x["id"] for x in client.get(bids_url, **owner1).json()["items"]] == [bid1_id]
    assert client.get(bids_url, **other_shipper).status_code == 403

    # M7: another bidder denied.
    assert client.get(f"/api/v1/bids/{bid1_id}", **owner1).status_code == 200
    assert client.get(f"/api/v1/bids/{bid1_id}", **shipper).status_code == 200
    assert client.get(f"/api/v1/bids/{bid1_id}", **owner2).status_code == 403

    # Non-OPEN load returns 409 LOAD_NOT_OPEN.
    Load.objects.filter(pk=load["id"]).update(status="AWARDED")
    closed = _post(client, bids_url, {"amountMinor": 75_000}, owner2, key=f"b-{uuid4().hex[:12]}")
    assert closed.status_code == 409 and closed.json()["error"] == "LOAD_NOT_OPEN"


@pytest.mark.req("FR-05")
def test_m9_award_read_permissions(api_client):
    from freight_matching.models import Award, Bid, Load

    client, mint = api_client
    shipper_id, shipper = mint("SHIPPER")
    winner_id, winner = mint("TRUCK_OWNER")
    broker_id, broker = mint("BROKER")
    _, finance = mint("FINANCE_OFFICER")
    _, outsider = mint("TRUCK_OWNER")

    load = Load.objects.create(
        shipper_id=shipper_id,
        origin="Addis",
        destination="Hawassa",
        weight_kg=300,
        price_min_minor=10_000,
        price_max_minor=20_000,
        status="AWARDED",
    )
    bid = Bid.objects.create(
        load=load,
        bidder_id=broker_id,
        bidder_role="BROKER",
        truck_owner_id=winner_id,
        amount_minor=15_000,
        status="WON",
    )
    Award.objects.create(
        load=load,
        bid=bid,
        shipper_id=shipper_id,
        truck_owner_id=winner_id,
        broker_id=broker_id,
        amount_minor=15_000,
        currency="ETB",
        awarded_by=shipper_id,
    )
    url = f"{LOADS}/{load.id}/award"
    for auth in (shipper, winner, broker, finance):
        assert client.get(url, **auth).status_code == 200
    for denied in (outsider, mint("CUSTOMS_AGENT")[1], mint("ADMIN")[1], mint("BROKER")[1]):
        assert client.get(url, **denied).status_code == 403
    assert client.get(f"{LOADS}/{uuid4()}/award", **finance).status_code == 404


@pytest.mark.req("FR-17")
def test_auth_missing_service_and_wrong_audience_rejected(api_client):
    client, mint = api_client
    _, service_auth = mint("SERVICE")
    _, wrong_aud = mint("SHIPPER", audience="freight-internal")

    assert client.get(LOADS).status_code == 401
    assert client.get(LOADS, **service_auth).status_code == 401
    assert client.get(LOADS, **wrong_aud).status_code == 401


@pytest.mark.req("FR-02")
def test_m2_pagination_status_filter_and_cache_isolation(api_client, monkeypatch):
    from django.conf import settings
    from freight_matching import cache as cache_mod
    from freight_matching.models import Load

    client, mint = api_client
    shipper_id, shipper = mint("SHIPPER")
    _, owner = mint("TRUCK_OWNER")

    from tests.test_cache import FakeRedis

    fake_redis = FakeRedis()
    fake_cache = cache_mod.OpenLoadsCache(client=fake_redis, enabled=True, ttl_seconds=5)
    monkeypatch.setattr(cache_mod, "_cached_instance", fake_cache)
    monkeypatch.setattr(
        cache_mod,
        "_cached_config",
        (
            bool(settings.MATCHING_CACHE_ENABLED),
            settings.MATCHING_REDIS_HOST,
            int(settings.MATCHING_REDIS_PORT),
            int(settings.MATCHING_CACHE_TTL_SECONDS),
        ),
    )

    created_ids = []
    for i in range(3):
        res = _post(
            client,
            LOADS,
            {
                "origin": f"Origin-{i}",
                "destination": "Djibouti",
                "weightKg": "100.00",
                "priceMinMinor": 10_000,
                "priceMaxMinor": 20_000,
            },
            shipper,
            key=f"pg-{i}-{uuid4().hex[:10]}",
        )
        assert res.status_code == 201
        created_ids.append(res.json()["id"])

    # Invalid status and invalid cursor return 400.
    bad_status = client.get(f"{LOADS}?status=BOGUS", **owner)
    assert bad_status.status_code == 400
    bad_cursor = client.get(f"{LOADS}?cursor=not-valid", **owner)
    assert bad_cursor.status_code == 400 and bad_cursor.json()["error"] == "INVALID_CURSOR"

    # Keyset pagination continuity across pages (public cache enabled).
    page1 = client.get(f"{LOADS}?limit=2", **owner)
    assert page1.status_code == 200
    p1 = page1.json()
    assert len(p1["items"]) == 2 and p1["nextCursor"] is not None
    assert all("shipperId" not in x and "cancelReason" not in x for x in p1["items"])

    page2 = client.get(f"{LOADS}?limit=2&cursor={p1['nextCursor']}", **owner)
    assert page2.status_code == 200
    p2 = page2.json()
    seen = {x["id"] for x in p1["items"]} | {x["id"] for x in p2["items"]}
    assert set(created_ids) <= seen
    assert not ({x["id"] for x in p1["items"]} & {x["id"] for x in p2["items"]})

    # Cache hit on public OPEN list never leaks shipperId to shipper calling without mine=true.
    pub_shipper = client.get(f"{LOADS}?status=OPEN&limit=2", **shipper)
    assert pub_shipper.status_code == 200
    assert all("shipperId" not in x for x in pub_shipper.json()["items"])

    # mine=true bypasses cache and includes shipperId.
    mine = client.get(f"{LOADS}?mine=true&limit=2", **shipper)
    assert mine.status_code == 200
    assert all(x["shipperId"] == shipper_id for x in mine.json()["items"])

    # Non-OPEN status filtering bypasses open-loads cache.
    Load.objects.filter(pk=created_ids[0]).update(status="AWARDED")
    awarded = client.get(f"{LOADS}?status=AWARDED", **owner)
    assert awarded.status_code == 200
    assert any(x["id"] == created_ids[0] for x in awarded.json()["items"])

    # M1 commit invalidates cached M2 open list.
    new_load = _post(
        client,
        LOADS,
        {
            "origin": "Fresh",
            "destination": "Port",
            "weightKg": "250.00",
            "priceMinMinor": 10_000,
            "priceMaxMinor": 20_000,
        },
        shipper,
        key=f"inv-{uuid4().hex[:10]}",
    ).json()
    refreshed = client.get(f"{LOADS}?limit=2", **owner).json()
    assert refreshed["items"][0]["id"] == new_load["id"]

    # Cache disabled still serves M2 identically.
    disabled_cache = cache_mod.OpenLoadsCache(client=None, enabled=False, ttl_seconds=5)
    monkeypatch.setattr(cache_mod, "_cached_instance", disabled_cache)
    res_disabled = client.get(f"{LOADS}?limit=2", **owner)
    assert res_disabled.status_code == 200
    assert res_disabled.json()["items"][0]["id"] == new_load["id"]


@pytest.mark.req("FR-03", "FR-04")
def test_m5_idempotency_broker_audit_and_m6_m7_role_denials(api_client):
    from unittest.mock import patch

    from django.db import IntegrityError, connection
    from freight_matching.models import Bid

    client, mint = api_client
    _, shipper = mint("SHIPPER")
    _, owner = mint("TRUCK_OWNER")
    _, broker = mint("BROKER")
    delegated_owner = str(uuid4())

    load = _post(
        client,
        LOADS,
        {
            "origin": "Mekelle",
            "destination": "Djibouti",
            "weightKg": 300,
            "priceMinMinor": 10_000,
            "priceMaxMinor": 50_000,
        },
        shipper,
        key=f"ml-{uuid4().hex[:10]}",
    ).json()
    bids_url = f"{LOADS}/{load['id']}/bids"

    # Missing Idempotency-Key returns 400.
    missing_key = client.post(
        bids_url,
        data=json.dumps({"amountMinor": 20_000}),
        content_type="application/json",
        **owner,
    )
    assert missing_key.status_code == 400
    assert missing_key.json()["error"] == "INVALID_IDEMPOTENCY_KEY"

    # Valid broker bid + idempotent replay + key mismatch.
    key = f"bk-{uuid4().hex[:12]}"
    body = {"amountMinor": 25_000, "onBehalfOfTruckOwnerId": delegated_owner}
    created = _post(client, bids_url, body, broker, key=key)
    assert created.status_code == 201
    bid_id = created.json()["id"]

    replay = _post(client, bids_url, body, broker, key=key)
    assert replay.status_code == 201 and replay.json() == created.json()

    mismatch = _post(
        client,
        bids_url,
        {"amountMinor": 30_000, "onBehalfOfTruckOwnerId": delegated_owner},
        broker,
        key=key,
    )
    assert mismatch.status_code == 422 and mismatch.json()["error"] == "IDEMPOTENCY_MISMATCH"

    # The replay is audited separately and does not create another bid.
    assert Bid.objects.filter(load_id=load["id"]).count() == 1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT outcome, detail FROM audit_log WHERE action='BID_PLACE' AND resource_id=%s",
            [bid_id],
        )
        rows = cursor.fetchall()
    by_outcome = {}
    for outcome, detail in rows:
        if isinstance(detail, str):
            detail = json.loads(detail)
        by_outcome.setdefault(outcome, []).append(detail)
    assert set(by_outcome) == {"SUCCESS", "REPLAY"}
    assert by_outcome["SUCCESS"] == [{"onBehalfOf": delegated_owner}]
    assert by_outcome["REPLAY"] == [{}]

    # Unexpected IntegrityError is NOT misclassified as 409 BID_EXISTS.
    with patch(
        "freight_matching.views.Bid.objects.create",
        side_effect=IntegrityError("unexpected constraint"),
    ):
        with pytest.raises(IntegrityError, match="unexpected constraint"):
            _post(client, bids_url, {"amountMinor": 20_000}, owner, key=f"err-{uuid4().hex[:10]}")

    # M6 and M7 unauthorized roles return 403.
    for role in ("CUSTOMS_AGENT", "FINANCE_OFFICER", "ADMIN"):
        _, auth = mint(role)
        assert client.get(bids_url, **auth).status_code == 403
        assert client.get(f"/api/v1/bids/{bid_id}", **auth).status_code == 403
    _, other_broker = mint("BROKER")
    assert client.get(f"/api/v1/bids/{bid_id}", **other_broker).status_code == 403


@pytest.mark.req("FR-04")
def test_m7_role_and_ownership_with_matching_user_ids(api_client):
    """Unauthorized roles must never bypass M7 even when their sub matches bid.bidder_id."""
    client, mint = api_client
    _, shipper = mint("SHIPPER")
    _, other_shipper = mint("SHIPPER")
    owner_id, owner = mint("TRUCK_OWNER")
    _, other_owner = mint("TRUCK_OWNER")
    broker_id, broker = mint("BROKER")
    _, other_broker = mint("BROKER")
    delegated_owner = str(uuid4())

    load = _post(
        client,
        LOADS,
        {
            "origin": "Dire Dawa",
            "destination": "Djibouti",
            "weightKg": 400,
            "priceMinMinor": 20_000,
            "priceMaxMinor": 80_000,
        },
        shipper,
        key=f"m7l-{uuid4().hex[:10]}",
    ).json()
    bids_url = f"{LOADS}/{load['id']}/bids"

    owner_bid = _post(
        client, bids_url, {"amountMinor": 30_000}, owner, key=f"m7o-{uuid4().hex[:10]}"
    ).json()
    broker_bid = _post(
        client,
        bids_url,
        {"amountMinor": 35_000, "onBehalfOfTruckOwnerId": delegated_owner},
        broker,
        key=f"m7b-{uuid4().hex[:10]}",
    ).json()
    owner_bid_url = f"/api/v1/bids/{owner_bid['id']}"
    broker_bid_url = f"/api/v1/bids/{broker_bid['id']}"

    # Authorized reads.
    assert client.get(owner_bid_url, **owner).status_code == 200
    assert client.get(broker_bid_url, **broker).status_code == 200
    assert client.get(owner_bid_url, **shipper).status_code == 200
    assert client.get(broker_bid_url, **shipper).status_code == 200

    # Other bidders and non-owning shipper denied.
    assert client.get(owner_bid_url, **other_owner).status_code == 403
    assert client.get(owner_bid_url, **other_broker).status_code == 403
    assert client.get(broker_bid_url, **other_broker).status_code == 403
    assert client.get(owner_bid_url, **other_shipper).status_code == 403

    # Unauthorized roles carrying the EXACT bidder UUID must still receive 403.
    for role in ("ADMIN", "CUSTOMS_AGENT", "FINANCE_OFFICER", "SHIPPER"):
        _, spoof_role_owner = mint(role, user_id=owner_id)
        _, spoof_role_broker = mint(role, user_id=broker_id)
        assert client.get(owner_bid_url, **spoof_role_owner).status_code == 403
        assert client.get(broker_bid_url, **spoof_role_broker).status_code == 403

    # Non-existent bid returns 404 for allowed roles, 403 for forbidden roles.
    assert client.get(f"/api/v1/bids/{uuid4()}", **owner).status_code == 404
    assert client.get(f"/api/v1/bids/{uuid4()}", **mint("ADMIN")[1]).status_code == 403


@pytest.mark.req("FR-02", "FR-04")
def test_malformed_uuids_and_unknown_routes_return_json_errors(api_client):
    from django.test import override_settings

    client, mint = api_client
    _, owner = mint("TRUCK_OWNER")
    correlation = f"corr-{uuid4().hex[:12]}"

    with override_settings(DEBUG=False):
        for path in (
            f"{LOADS}/not-a-uuid",
            "/api/v1/bids/bad-id",
            "/api/v1/does-not-exist",
        ):
            res = client.get(path, HTTP_X_CORRELATION_ID=correlation, **owner)
            assert res.status_code == 404
            assert res["Content-Type"].startswith("application/json")
            assert res["X-Correlation-Id"] == correlation
            body = res.json()
            assert set(body) == {"timestamp", "status", "error", "correlationId", "message"}
            assert body["status"] == 404
            assert body["error"] == "NOT_FOUND"
            assert body["correlationId"] == correlation
