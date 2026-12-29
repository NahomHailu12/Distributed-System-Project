from secrets import token_urlsafe
from uuid import uuid4

import pytest
from test_endpoints import LOGOUT, PROFILE, TOKEN, bearer, error, login, post

JWKS = "/.well-known/jwks.json"


@pytest.mark.req("FR-17")
@pytest.mark.parametrize("name", ["matching-service", "escrow-service", "shipment-event-service"])
def test_service_grant(client, credentials, name, caplog):
    from django.db import connection
    from freight_auth.models import RefreshToken
    from freight_platform.errors import PlatformError
    from freight_platform.jwt import JwksCache, TokenVerifier

    count = RefreshToken.objects.count()
    body = {"grant_type": "client_credentials", "client_id": name, "secret": credentials[name]}
    response = post(client, TOKEN, body, HTTP_IDEMPOTENCY_KEY="ignored-key")
    assert response.status_code == 200 and response["Cache-Control"] == "no-store"
    tokens = response.json()
    assert set(tokens) == {"accessToken", "expiresIn"} and tokens["expiresIn"] == 300
    assert RefreshToken.objects.count() == count
    cache = JwksCache("in-process", fetch=lambda _: client.get(JWKS).json())
    service = TokenVerifier(cache, audience="freight-internal")
    user = TokenVerifier(cache, audience="freight-api")
    claims = service.verify(tokens["accessToken"])
    assert claims["iss"] == "freight-auth" and claims["aud"] == "freight-internal"
    assert claims["sub"] == name and claims["roles"] == ["SERVICE"]
    assert claims["exp"] - claims["iat"] == 300
    with pytest.raises(PlatformError):
        user.verify(tokens["accessToken"])
    with pytest.raises(PlatformError):
        service.verify(login(client, credentials)["accessToken"])
    error(client.get(PROFILE, **bearer(tokens)), 401)
    error(post(client, LOGOUT, {}, **bearer(tokens)), 401)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT actor_id, actor_role, detail FROM audit_log WHERE correlation_id=%s",
            [response["X-Correlation-Id"]],
        )
        actor, role, detail = cursor.fetchone()
        assert actor and role == "SERVICE" and detail in ("{}", {})
        cursor.execute("SELECT count(*) FROM idempotency_keys WHERE key='ignored-key'")
        assert cursor.fetchone() == (0,)
    assert all(value not in caplog.text for value in (credentials[name], tokens["accessToken"]))


@pytest.mark.req("FR-18")
def test_denied_clients(client, credentials):
    from django.db import connection
    from freight_auth.models import ServiceClient

    name = "matching-service"
    body = {"grant_type": "client_credentials", "client_id": name, "secret": credentials[name]}
    error(post(client, TOKEN, {"grant_type": "client_credentials"}), 400)
    ServiceClient.objects.filter(pk=name).update(is_active=False)
    try:
        for bad in ({}, {"client_id": "unknown"}, {"secret": token_urlsafe()}):
            correlation = str(uuid4())
            response = post(client, TOKEN, body | bad, HTTP_X_CORRELATION_ID=correlation)
            assert error(response, 401) == "INVALID_CREDENTIALS"
            assert credentials[name] not in response.content.decode()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT outcome, http_status, actor_id FROM audit_log WHERE correlation_id=%s",
                    [correlation],
                )
                assert cursor.fetchall() == [("DENIED", 401, None)]
    finally:
        ServiceClient.objects.filter(pk=name).update(is_active=True)


@pytest.mark.req("FR-17")
def test_discovery_and_public_keys(client, monkeypatch, auth_db, credentials):
    from datetime import timedelta

    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from django.utils import timezone
    from freight_auth.keys import issuer_key
    from freight_auth.models import SigningKey

    origin = "https://auth.example.test"
    response = client.get(
        "/.well-known/openid-configuration",
        HTTP_HOST="attacker.invalid",
        HTTP_X_FORWARDED_HOST="spoof.invalid",
    )
    document = response.json()
    assert document["issuer"] == "freight-auth"
    assert document["token_endpoint"] == origin + TOKEN
    assert document["refresh_endpoint"] == origin + "/api/v1/auth/refresh"
    assert document["jwks_uri"] == origin + JWKS
    assert document["id_token_signing_alg_values_supported"] == ["RS256"]
    active = SigningKey.objects.get(status="ACTIVE")
    path = auth_db / "retiring.pem"
    path.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    with monkeypatch.context() as retiring_key:
        retiring_key.setenv("AUTH_SIGNING_KEY_FILE", str(path))
        private, kid, pem = issuer_key()
    record = SigningKey.objects.create(kid=kid, public_pem=pem, status="RETIRING")
    try:
        result = client.get(JWKS)
        assert result["Cache-Control"] == "public, max-age=30"
        keys = result.json()["keys"]
        assert {key["kid"] for key in keys} == {active.pk, kid}
        for key in keys:
            assert set(key) == {"kid", "alg", "use", "kty", "n", "e"}
            assert (key["alg"], key["use"], key["kty"]) == ("RS256", "sig", "RSA")
        tokens = login(client, credentials)
        claims = jwt.decode(tokens["accessToken"], options={"verify_signature": False})
        retiring = {
            "accessToken": jwt.encode(claims, private, algorithm="RS256", headers={"kid": kid})
        }
        assert client.get(PROFILE, **bearer(retiring)).status_code == 200
        assert client.get(PROFILE, **bearer(tokens)).status_code == 200
        record.retire_after = timezone.now() - timedelta(seconds=1)
        record.save()
        error(client.get(PROFILE, **bearer(retiring)), 401)
        assert [k["kid"] for k in client.get(JWKS).json()["keys"]] == [active.pk]
        record.status = "RETIRED"
        record.retire_after = None
        record.save()
        error(client.get(PROFILE, **bearer(retiring)), 401)
        assert [k["kid"] for k in client.get(JWKS).json()["keys"]] == [active.pk]
    finally:
        record.delete()
