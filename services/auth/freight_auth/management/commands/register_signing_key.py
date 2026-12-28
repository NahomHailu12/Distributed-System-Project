from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from freight_platform.errors import PlatformError

from ...keys import issuer_key
from ...models import SigningKey


class Command(BaseCommand):
    help = "Register the issuer's public key once, rejecting conflicting key material."

    def handle(self, *args, **options):
        try:
            _, kid, pem = issuer_key()
        except PlatformError as exc:
            raise CommandError(
                "Expected a private RSA key of at least 2048 bits in AUTH_SIGNING_KEY_FILE"
            ) from exc
        with transaction.atomic():
            try:
                record, _ = SigningKey.objects.get_or_create(kid=kid, defaults={"public_pem": pem})
            except IntegrityError:
                raise CommandError("A different signing key is active") from None
            if record.status != "ACTIVE" or record.public_pem != pem:
                raise CommandError("Signing key conflicts with the registered key")
        self.stdout.write("Active public key registered")
