"""Run Auth in its own PostgreSQL schema alongside the platform's Django tests."""

import os
import sys
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def write_private(path, value):
    path.write_text(value)
    path.chmod(0o600)


@pytest.fixture(scope="module")
def auth_db(tmp_path_factory):
    dsn = os.getenv("FREIGHT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set FREIGHT_TEST_POSTGRES_DSN to a disposable auth_db")
    import django
    import psycopg2
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from django.apps import apps
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder
    from django.db.utils import ConnectionHandler
    from django.test import override_settings
    from psycopg2.extensions import parse_dsn

    params = parse_dsn(dsn)
    if params.get("dbname") != "auth_db":
        pytest.skip("Auth integration tests require a disposable auth_db")
    directory = tmp_path_factory.mktemp("auth")
    for filename in ("django.secret", "db.secret"):
        write_private(directory / filename, token_urlsafe(48))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    write_private(directory / "issuer.pem", pem.decode())

    schema = "auth_test_" + uuid4().hex
    with pytest.MonkeyPatch.context() as env:
        env.setenv("AUTH_DB_HOST", params.get("host", "localhost"))
        env.setenv("AUTH_DB_PORT", params.get("port", "5432"))
        env.setenv("AUTH_DB_USER", params.get("user", "postgres"))
        env.setenv("AUTH_DB_PASSWORD_FILE", str(directory / "db.secret"))
        env.setenv("AUTH_DJANGO_SECRET_FILE", str(directory / "django.secret"))
        env.setenv("AUTH_SIGNING_KEY_FILE", str(directory / "issuer.pem"))
        env.setenv("AUTH_ALLOWED_HOSTS", "testserver")
        env.setenv("AUTH_INSTANCE", "test")
        env.setenv("FREIGHT_ENV", "test")
        env.setenv("AUTH_PUBLIC_ORIGIN", "https://auth.example.test")
        from freight_auth import settings as config

        if not settings.configured:
            settings.configure(SECRET_KEY=token_urlsafe(48), DATABASES={"default": {}})
        if not apps.ready:
            django.setup()
        overrides = {k: v for k, v in vars(config).items() if k.isupper() and k != "DATABASES"}
        db = config.DATABASES["default"].copy()
        db.update(
            PASSWORD=params.get("password", ""),
            OPTIONS={"options": f"-c search_path={schema},public"},
        )
        old = connections["default"]
        admin = psycopg2.connect(dsn)
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
        try:
            connections.databases["default"] = ConnectionHandler({"default": db}).settings[
                "default"
            ]
            del connections["default"]
            with override_settings(**overrides):
                # Keep public visible for citext, but never inherit a migration
                # history from a previously initialized auth_db.
                connection = connections["default"]
                with connection.schema_editor() as editor:
                    editor.create_model(MigrationRecorder.Migration)
                call_command("platform_migrate", verbosity=0)
                yield directory
        finally:
            connections["default"].close()
            connections.databases["default"] = old.settings_dict
            connections["default"] = old
            with admin.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            admin.close()


@pytest.fixture(scope="module")
def credentials(auth_db):
    from django.core.management import call_command
    from freight_auth.management.commands.seed_auth import CLIENTS, USERS

    passwords = {name: token_urlsafe(32) for name in (*USERS, *CLIENTS)}
    for name, value in passwords.items():
        write_private(auth_db / f"{name}.secret", value)
    call_command("seed_auth", secrets_dir=auth_db)
    call_command("register_signing_key")
    return passwords


@pytest.fixture
def client(credentials):
    from django.test import Client

    return Client()
