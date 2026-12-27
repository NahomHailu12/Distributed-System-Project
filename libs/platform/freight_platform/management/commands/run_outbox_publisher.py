"""Run the dedicated outbox publisher worker."""

import signal
from threading import Event

from django.core.management.base import BaseCommand

from freight_platform.amqp import connection_parameters
from freight_platform.outbox import ConfirmedPublisher, run_publisher


class Command(BaseCommand):
    help = "Publish pending outbox rows with broker confirms."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        stopped = Event()
        previous = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: stopped.set())
        try:
            publisher = ConfirmedPublisher(connection_parameters())
            run_publisher(publisher, using=options["database"], stopped=stopped.is_set)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
