from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from freight_platform.errors import PlatformError

from ...config import secret
from ...keys import _kid, issuer_key
from ...models import SigningKey


class Command(BaseCommand):
    help = "Register the issuer's public key once, rejecting conflicting key material."

    def add_arguments(self, parser):
        parser.add_argument("--public-only", action="store_true")

    def handle(self, *args, **options):
        try:
            if options["public_only"]:
                key = serialization.load_pem_public_key(secret("AUTH_PUBLIC_KEY_FILE").encode())
                if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
                    raise ValueError
                kid = _kid(key)
                pem = key.public_bytes(
                    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
                ).decode("ascii")
            else:
                _, kid, pem = issuer_key()
        except (ImproperlyConfigured, PlatformError, TypeError, ValueError):
            raise CommandError("Expected a valid RSA signing key of at least 2048 bits") from None
        with transaction.atomic():
            try:
                record, _ = SigningKey.objects.get_or_create(kid=kid, defaults={"public_pem": pem})
            except IntegrityError:
                raise CommandError("A different signing key is active") from None
            if record.status != "ACTIVE" or record.public_pem != pem:
                raise CommandError("Signing key conflicts with the registered key")
        self.stdout.write("Active public key registered")
