"""Run a service-provided handler on an LLD consumer queue."""

from django.core.management.base import BaseCommand
from django.utils.module_loading import import_string

from freight_platform.amqp import connection_parameters
from freight_platform.consumer import QUEUE_BINDINGS, Consumer


class Command(BaseCommand):
    help = "Consume events with transactional deduplication and delayed retries."

    def add_arguments(self, parser):
        parser.add_argument("queue", choices=tuple(QUEUE_BINDINGS))
        parser.add_argument("handler", help="Dotted path to a function accepting (event, using)")
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        consumer = Consumer(
            options["queue"], import_string(options["handler"]), using=options["database"]
        )
        consumer.run(connection_parameters())
