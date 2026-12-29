"""One-shot setup for the isolated auth_db. The issuer runs as freight_auth."""

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from ...config import secret


class Command(BaseCommand):
    help = "Apply platform migrations and provision the Auth runtime role."

    def handle(self, *args, **options):
        if connection.settings_dict["NAME"] != "auth_db":
            raise CommandError("Expected auth_db")
        password = secret("AUTH_RUNTIME_PASSWORD_FILE")
        call_command("platform_migrate", verbosity=options["verbosity"])
        with transaction.atomic(), connection.cursor() as cursor:
            call_command("register_signing_key", public_only=True)
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname='freight_auth'")
            if not cursor.fetchone():
                cursor.execute("CREATE ROLE freight_auth")
            cursor.execute(
                "ALTER ROLE freight_auth LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                "NOREPLICATION NOBYPASSRLS PASSWORD %s",
                [password],
            )
            cursor.execute("GRANT CONNECT ON DATABASE auth_db TO freight_auth")
            cursor.execute("GRANT USAGE ON SCHEMA public TO freight_auth")
            cursor.execute("GRANT SELECT, UPDATE ON users, service_clients TO freight_auth")
            cursor.execute("REVOKE ALL ON signing_keys FROM freight_auth")
            cursor.execute("GRANT SELECT ON signing_keys TO freight_auth")
            cursor.execute("GRANT SELECT, INSERT ON audit_log TO freight_auth")
            cursor.execute(
                "GRANT SELECT, INSERT, UPDATE ON refresh_tokens, idempotency_keys TO freight_auth"
            )
            cursor.execute("GRANT USAGE ON SEQUENCE audit_log_id_seq TO freight_auth")
