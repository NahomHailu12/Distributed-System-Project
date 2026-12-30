import os
from pathlib import Path

from django.contrib.auth.hashers import make_password
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from ...config import read_secret
from ...models import ServiceClient, User

USERS = {
    "shipper": "SHIPPER",
    "truck_owner": "TRUCK_OWNER",
    "broker": "BROKER",
    "customs": "CUSTOMS_AGENT",
    "finance": "FINANCE_OFFICER",
    "admin": "ADMIN",
}
CLIENTS = ("matching-service", "escrow-service", "shipment-event-service")


class Command(BaseCommand):
    help = "Seed synthetic Auth identities from private files."

    def add_arguments(self, parser):
        parser.add_argument("--secrets-dir", type=Path, required=True)
        parser.add_argument("--rotate-credentials", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        if os.getenv("FREIGHT_ENV") not in {"lab", "test"}:
            raise CommandError("Synthetic seeding requires FREIGHT_ENV=lab or test")
        directory = options["secrets_dir"]
        rotate = options["rotate_credentials"]

        def credential(name):
            try:
                return make_password(read_secret(directory / f"{name}.secret"))
            except ImproperlyConfigured:
                raise CommandError(f"Missing or unsafe credential file for {name}") from None

        for name, role in USERS.items():
            user = User.objects.select_for_update().filter(username=name).first()
            if user is None:
                User.objects.create(username=name, role=role, password_hash=credential(name))
            elif user.role != role:
                raise CommandError(f"Conflicting role for seed user {name}")
            elif rotate:
                user.password_hash = credential(name)
                user.save(update_fields=["password_hash", "updated_at"])
        for name in CLIENTS:
            client = ServiceClient.objects.select_for_update().filter(client_id=name).first()
            if client is None:
                ServiceClient.objects.create(client_id=name, secret_hash=credential(name))
            elif rotate:
                client.secret_hash = credential(name)
                client.save(update_fields=["secret_hash"])
        self.stdout.write("Seed identities ready")
