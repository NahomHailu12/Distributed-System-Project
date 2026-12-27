"""Run all discovered migrations once, in a dedicated migration container."""

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connections


class Command(BaseCommand):
    help = "Apply the platform and service migrations to PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        if connections[options["database"]].vendor != "postgresql":
            raise CommandError("Platform migrations require PostgreSQL")
        call_command(
            "migrate",
            database=options["database"],
            interactive=False,
            verbosity=options["verbosity"],
            stdout=self.stdout,
            stderr=self.stderr,
        )
