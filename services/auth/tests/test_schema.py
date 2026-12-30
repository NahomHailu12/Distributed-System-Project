import os
from io import StringIO
from secrets import token_urlsafe

import pytest
from freight_auth.config import database_port, required, secret


@pytest.mark.req("T04")
def test_required_settings_and_private_files(monkeypatch, tmp_path):
    from django.core.exceptions import ImproperlyConfigured

    monkeypatch.delenv("AUTH_DB_USER", raising=False)
    with pytest.raises(ImproperlyConfigured, match="AUTH_DB_USER"):
        required("AUTH_DB_USER")
    monkeypatch.setenv("AUTH_DB_PORT", "65536")
    with pytest.raises(ImproperlyConfigured, match="AUTH_DB_PORT"):
        database_port()
    path = tmp_path / "auth.secret"
    monkeypatch.setenv("AUTH_DB_PASSWORD_FILE", str(path))
    cases = [("", 0o600)]
    if os.name == "posix":
        cases.append((token_urlsafe(), 0o644))
    for value, mode in cases:
        path.write_text(value)
        path.chmod(mode)
        with pytest.raises(ImproperlyConfigured, match="AUTH_DB_PASSWORD_FILE"):
            secret("AUTH_DB_PASSWORD_FILE")


@pytest.mark.req("T04")
def test_forward_only_schema_and_health(auth_db):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.db import connection
    from django.test import Client

    assert connection.settings_dict["NAME"] == "auth_db"
    with connection.cursor() as cursor:
        assert {
            "audit_log",
            "processed_events",
            "outbox",
            "idempotency_keys",
            "users",
            "service_clients",
            "signing_keys",
            "refresh_tokens",
        } <= set(connection.introspection.table_names(cursor))
        cursor.execute(
            "SELECT column_name, udt_name FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name='users'"
        )
        assert dict(cursor.fetchall())["username"] == "citext"
    call_command("platform_migrate", verbosity=0)
    call_command("makemigrations", "freight_auth", check=True, dry_run=True, verbosity=0)
    with pytest.raises(CommandError, match="Forward-only"):
        call_command("migrate", "freight_auth", "zero", verbosity=0)
    client = Client()
    assert client.get("/health").status_code == client.get("/ready").status_code == 200


@pytest.mark.req("FR-17")
def test_seeding_preserves_hashes_and_enforces_constraints(auth_db, credentials, monkeypatch):
    from django.contrib.auth.hashers import check_password
    from django.core.management import call_command
    from django.db import IntegrityError, transaction
    from freight_auth.models import ServiceClient, SigningKey, User

    def hashes():
        return dict(User.objects.values_list("username", "password_hash")) | dict(
            ServiceClient.objects.values_list("client_id", "secret_hash")
        )

    before = hashes()
    assert len(before) == 9 and User.objects.count() == 6 and ServiceClient.objects.count() == 3
    assert set(before) == set(credentials)
    for name, digest in before.items():
        assert digest.startswith("argon2$argon2id$")
        assert check_password(credentials[name], digest)
    key = SigningKey.objects.get()
    assert "PUBLIC KEY" in key.public_pem and "PRIVATE KEY" not in key.public_pem
    output = StringIO()
    call_command("seed_auth", secrets_dir=auth_db, stdout=output)
    call_command("register_signing_key", stdout=output)
    public = auth_db / "issuer.pub"
    public.write_text(key.public_pem)
    public.chmod(0o600)
    monkeypatch.setenv("AUTH_PUBLIC_KEY_FILE", str(public))
    monkeypatch.delenv("AUTH_SIGNING_KEY_FILE")
    call_command("register_signing_key", public_only=True, stdout=output)
    assert hashes() == before and SigningKey.objects.get().kid == key.kid
    assert all(value not in output.getvalue() for value in credentials.values())
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.create(username="SHIPPER", role="ADMIN", password_hash=before["admin"])
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.filter(username="admin").update(role="SERVICE")
    with pytest.raises(IntegrityError), transaction.atomic():
        ServiceClient.objects.update(role="ADMIN")
    with pytest.raises(IntegrityError), transaction.atomic():
        ServiceClient.objects.create(
            client_id="matching-service", secret_hash=before["matching-service"]
        )


@pytest.mark.req("T04")
def test_explicit_rotation_preserves_disabled_accounts(auth_db, credentials):
    from django.contrib.auth.hashers import check_password
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from freight_auth.models import ServiceClient, User

    user = User.objects.get(username="shipper")
    user.is_active = False
    user.save()
    client = ServiceClient.objects.get(client_id="matching-service")
    new_password = token_urlsafe(32)
    new_secret = token_urlsafe(32)
    (auth_db / "shipper.secret").write_text(new_password)
    (auth_db / "matching-service.secret").write_text(new_secret)
    call_command("seed_auth", secrets_dir=auth_db)
    user.refresh_from_db()
    assert check_password(credentials["shipper"], user.password_hash)
    missing = auth_db / "shipment-event-service.secret"
    missing.unlink()
    with pytest.raises(CommandError):
        call_command("seed_auth", secrets_dir=auth_db, rotate_credentials=True)
    user.refresh_from_db()
    assert check_password(credentials["shipper"], user.password_hash)
    missing.write_text(credentials["shipment-event-service"])
    missing.chmod(0o600)
    call_command("seed_auth", secrets_dir=auth_db, rotate_credentials=True)
    user.refresh_from_db()
    client.refresh_from_db()
    assert not user.is_active and check_password(new_password, user.password_hash)
    assert check_password(new_secret, client.secret_hash)
