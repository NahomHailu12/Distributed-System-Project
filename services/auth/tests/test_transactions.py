from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier

import pytest
from test_endpoints import TOKEN, bearer, error, login, post, refresh


@pytest.mark.req("FR-17")
def test_one_concurrent_refresh_wins(client, credentials):
    from django.db import connection
    from django.test import Client
    from freight_auth.models import RefreshToken

    raw = login(client, credentials)["refreshToken"]
    barrier = Barrier(6)

    def attempt():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid = cursor.fetchone()[0]
            barrier.wait(timeout=10)
            result = refresh(Client(), raw)
            return pid, result.status_code
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: attempt(), range(6)))
    assert len({pid for pid, _ in results}) == 6
    assert sorted(status for _, status in results) == [200, 401, 401, 401, 401, 401]
    old = RefreshToken.objects.get(token_hash=sha256(raw.encode()).hexdigest())
    assert old.revoked_at and old.replaced_by
    assert RefreshToken.objects.filter(session_id=old.session_id).count() == 2


@pytest.mark.req("FR-18")
def test_audit_failure_rolls_back_rotation(client, credentials, monkeypatch):
    from django.db import connection
    from freight_auth.models import RefreshToken
    from freight_platform import audit
    from freight_platform.errors import PlatformError

    raw = login(client, credentials)["refreshToken"]
    row = RefreshToken.objects.get(token_hash=sha256(raw.encode()).hexdigest())

    def fail(*args, **kwargs):
        raise PlatformError("AUDIT_UNAVAILABLE", "Audit unavailable", 503)

    monkeypatch.setattr(audit, "audit_success", fail)
    response = refresh(client, raw)
    assert error(response, 503) == "AUDIT_UNAVAILABLE"
    row.refresh_from_db()
    assert row.revoked_at is None and row.replaced_by is None
    assert RefreshToken.objects.filter(session_id=row.session_id).count() == 1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT outcome FROM audit_log WHERE correlation_id=%s", [response["X-Correlation-Id"]]
        )
        assert cursor.fetchall() == [("FAILED",)]


@pytest.mark.req("FR-17")
def test_missing_invalid_and_mismatched_signing_key(client, credentials, auth_db, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from freight_auth.models import RefreshToken, SigningKey

    tokens = login(client, credentials)
    original = RefreshToken.objects.get(
        token_hash=sha256(tokens["refreshToken"].encode()).hexdigest()
    )
    path = auth_db / "other.pem"
    monkeypatch.setenv("AUTH_SIGNING_KEY_FILE", str(path))
    for value in [
        None,
        b"invalid",
        rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    ]:
        if value:
            path.write_bytes(value)
            path.chmod(0o600)
        assert error(refresh(client, tokens["refreshToken"]), 503) == "AUTH_KEYS_UNAVAILABLE"
        original.refresh_from_db()
        assert original.revoked_at is None and original.replaced_by is None
        with pytest.raises(CommandError):
            call_command("register_signing_key")
    assert SigningKey.objects.count() == 1
    assert client.get("/api/v1/users/me", **bearer(tokens)).status_code == 200


@pytest.mark.req("FR-17")
def test_missing_active_record_fails_closed(client, credentials):
    from django.utils import timezone
    from freight_auth.models import SigningKey

    tokens = login(client, credentials)
    key = SigningKey.objects.get()
    SigningKey.objects.update(status="RETIRED", retire_after=timezone.now())
    try:
        error(refresh(client, tokens["refreshToken"]), 503)
        error(client.get("/api/v1/users/me", **bearer(tokens)), 503)
    finally:
        SigningKey.objects.filter(pk=key.pk).update(status="ACTIVE", retire_after=None)


@pytest.mark.req("T04")
def test_invalid_payloads_are_safe(client):
    for payload in [[], {}, {"grant_type": "password", "username": 12}]:
        error(post(client, TOKEN, payload), 400)
    error(client.post(TOKEN, b"{", content_type="application/json"), 400)
    error(client.post(TOKEN, b" " * 65537, content_type="application/json"), 413)
