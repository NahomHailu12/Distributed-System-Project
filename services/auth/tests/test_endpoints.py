import json
import time
from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest

TOKEN = "/api/v1/auth/token"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
PROFILE = "/api/v1/users/me"


def post(client, path, data, **headers):
    return client.post(path, data, content_type="application/json", **headers)


def login(client, credentials, name="shipper"):
    response = post(
        client,
        TOKEN,
        {"grant_type": "password", "username": name.upper(), "password": credentials[name]},
    )
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    return response.json()


def bearer(tokens):
    return {"HTTP_AUTHORIZATION": "Bearer " + tokens["accessToken"]}


def refresh(client, token, **headers):
    return post(client, REFRESH, {"refreshToken": token}, **headers)


def error(response, status):
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"status", "timestamp", "error", "message", "correlationId"}
    assert body["status"] == status and body["correlationId"] == response["X-Correlation-Id"]
    return body["error"]


@pytest.mark.req("FR-17")
@pytest.mark.parametrize(
    "name,role",
    [
        ("shipper", "SHIPPER"),
        ("truck_owner", "TRUCK_OWNER"),
        ("broker", "BROKER"),
        ("customs", "CUSTOMS_AGENT"),
        ("finance", "FINANCE_OFFICER"),
        ("admin", "ADMIN"),
    ],
)
def test_password_grant_and_profile(client, credentials, name, role):
    import jwt
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from freight_auth.models import RefreshToken, SigningKey, User
    from freight_platform.jwt import JwksCache, TokenVerifier
    from jwt.algorithms import RSAAlgorithm

    key = SigningKey.objects.get(status="ACTIVE")
    public = load_pem_public_key(key.public_pem.encode())
    jwk = json.loads(RSAAlgorithm.to_jwk(public)) | {"kid": key.kid, "alg": "RS256"}
    cache = JwksCache("in-process", fetch=lambda _: {"keys": [jwk]})
    verifier = TokenVerifier(cache, audience="freight-api")
    user = User.objects.get(username=name)
    response = login(client, credentials, name)
    assert set(response) == {"accessToken", "refreshToken", "expiresIn"}
    header = jwt.get_unverified_header(response["accessToken"])
    assert header["kid"] == key.kid and header["alg"] == "RS256"
    claims = verifier.verify(response["accessToken"])
    assert set(claims) == {"iss", "aud", "roles", "sub", "iat", "exp", "jti"}
    assert claims["sub"] == str(user.pk) and claims["roles"] == [role]
    assert claims["iss"] == "freight-auth" and claims["aud"] == "freight-api"
    assert claims["exp"] - claims["iat"] == response["expiresIn"] == 900
    assert abs(time.time() - claims["iat"]) < 10 and UUID(claims["jti"]).version == 4
    digest = sha256(response["refreshToken"].encode()).hexdigest()
    row = RefreshToken.objects.get(token_hash=digest)
    assert row.user == user and row.revoked_at is None
    assert abs((row.expires_at - row.created_at).total_seconds() - 604800) < 1
    profile = client.get(
        PROFILE, **bearer(response), HTTP_X_USER_ID=str(uuid4()), HTTP_X_USER_ROLES="ADMIN"
    )
    assert profile.status_code == 200
    assert profile.json() == {"id": str(user.pk), "username": name, "role": role}


@pytest.mark.req("FR-18")
def test_denied_login_is_durable_and_safe(client, credentials, caplog):
    from django.db import connection
    from freight_auth.models import RefreshToken

    wrong = token_urlsafe(32)
    correlation = str(uuid4())
    count = RefreshToken.objects.count()
    response = post(
        client,
        TOKEN,
        {"grant_type": "password", "username": "shipper", "password": wrong},
        HTTP_X_CORRELATION_ID=correlation,
    )
    assert error(response, 401) == "INVALID_CREDENTIALS"
    assert RefreshToken.objects.count() == count
    connection.close()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT action,outcome,http_status,actor_id,detail FROM audit_log "
            "WHERE correlation_id=%s",
            [correlation],
        )
        assert cursor.fetchall() == [("AUTH_LOGIN", "DENIED", 401, None, "{}")]
    assert wrong not in response.content.decode() and wrong not in caplog.text
    assert credentials["shipper"] not in caplog.text


@pytest.mark.req("FR-17")
def test_disabled_user_and_unsupported_grant(client, credentials):
    from freight_auth.models import User

    pair = login(client, credentials)
    user = User.objects.get(username="shipper")
    user.is_active = False
    user.save()
    try:
        error(client.get(PROFILE, **bearer(pair)), 401)
        error(refresh(client, pair["refreshToken"]), 401)
        error(
            post(
                client,
                TOKEN,
                {
                    "grant_type": "password",
                    "username": user.username,
                    "password": credentials["shipper"],
                },
            ),
            401,
        )
    finally:
        user.is_active = True
        user.save()
    assert error(post(client, TOKEN, {"grant_type": "client_credentials"}), 400) == (
        "UNSUPPORTED_GRANT_TYPE"
    )
    error(
        post(
            client,
            TOKEN,
            {"grant_type": "password", "username": "absent", "password": token_urlsafe()},
        ),
        401,
    )


@pytest.mark.req("FR-17")
def test_invalid_bearer_and_listener_audience(client, credentials):
    import jwt
    from freight_auth.keys import issuer_key

    token = login(client, credentials)["accessToken"]
    claims = jwt.decode(token, options={"verify_signature": False})
    private, kid, _ = issuer_key()
    error(client.get(PROFILE, HTTP_X_USER_ROLES="ADMIN"), 401)
    error(client.get(PROFILE, HTTP_AUTHORIZATION="Bearer invalid"), 401)
    for changes in [
        {"aud": "freight-internal"},
        {"exp": claims["iat"] - 60},
        {"roles": ["SERVICE"]},
        {"sub": str(uuid4())},
        {"roles": ["ADMIN"]},
        {"sub": "unknown"},
    ]:
        bad = jwt.encode(claims | changes, private, algorithm="RS256", headers={"kid": kid})
        error(client.get(PROFILE, HTTP_AUTHORIZATION="Bearer " + bad), 401)


@pytest.mark.req("FR-17")
def test_rotation_expiry_and_no_token_replay(client, credentials, caplog):
    from django.db import connection
    from django.utils import timezone
    from freight_auth.models import RefreshToken

    key = {"HTTP_IDEMPOTENCY_KEY": "ignored-token-key"}
    body = {"grant_type": "password", "username": "broker", "password": credentials["broker"]}
    first = post(client, TOKEN, body, **key).json()
    second = post(client, TOKEN, body, **key).json()
    from django.conf import settings

    verifier = settings.FREIGHT_TOKEN_VERIFIER
    assert (
        verifier.verify(first["accessToken"])["jti"]
        != verifier.verify(second["accessToken"])["jti"]
    )
    old = first["refreshToken"]
    response = refresh(client, old, **key)
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    replacement = response.json()
    new = replacement["refreshToken"]
    assert old != new
    row = RefreshToken.objects.get(token_hash=sha256(old.encode()).hexdigest())
    assert row.revoked_at and row.replaced_by.token_hash == sha256(new.encode()).hexdigest()
    assert row.session_id == row.replaced_by.session_id
    error(refresh(client, old, **key), 401)
    assert refresh(client, new).status_code == 200
    expired = second["refreshToken"]
    RefreshToken.objects.filter(token_hash=sha256(expired.encode()).hexdigest()).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    error(refresh(client, expired), 401)
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM idempotency_keys WHERE key=%s", ["ignored-token-key"])
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT detail::text FROM audit_log")
        details = str(cursor.fetchall())
    assert all(
        x not in caplog.text + details
        for x in (old, new, first["accessToken"], credentials["broker"])
    )


@pytest.mark.req("NFR-07")
def test_logout_revokes_only_owned_chain_and_replays(client, credentials):
    from django.db import connection
    from freight_auth.models import RefreshToken

    pair = login(client, credentials)
    separate = login(client, credentials)
    other = login(client, credentials, "admin")
    body = {"refreshToken": pair["refreshToken"]}
    latest = refresh(client, body["refreshToken"]).json()
    headers = {"HTTP_IDEMPOTENCY_KEY": "logout-unique"}
    error(post(client, LOGOUT, body, **headers), 401)
    error(post(client, LOGOUT, body, **bearer(pair)), 400)
    error(post(client, LOGOUT, body, **headers, **bearer(other)), 403)
    error(
        post(client, LOGOUT, body, HTTP_IDEMPOTENCY_KEY=body["refreshToken"], **bearer(pair)), 400
    )
    assert (
        RefreshToken.objects.get(
            token_hash=sha256(latest["refreshToken"].encode()).hexdigest()
        ).revoked_at
        is None
    )
    for _ in range(2):
        result = post(client, LOGOUT, body, **headers, **bearer(pair))
        assert result.status_code == 204 and result.content == b""
    error(
        post(client, LOGOUT, {"refreshToken": separate["refreshToken"]}, **headers, **bearer(pair)),
        422,
    )
    error(refresh(client, latest["refreshToken"]), 401)
    assert refresh(client, separate["refreshToken"]).status_code == 200
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT status_code,response FROM idempotency_keys WHERE key='logout-unique'"
        )
        status, stored = cursor.fetchone()
        assert status == 204 and stored in (None, "null")
        cursor.execute(
            "SELECT count(*) FROM audit_log WHERE action='AUTH_LOGOUT' AND outcome='SUCCESS'"
        )
        assert cursor.fetchone() == (1,)
