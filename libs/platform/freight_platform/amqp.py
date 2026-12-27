"""Read broker credentials from a secret file (LLD 8.11)."""

from pathlib import Path

from django.conf import settings


def connection_parameters():
    import pika

    path = getattr(settings, "FREIGHT_AMQP_URL_FILE", None)
    if not path:
        raise RuntimeError("FREIGHT_AMQP_URL_FILE must point to the broker URL secret")
    url = Path(path).read_text(encoding="utf-8").strip()
    if not url:
        raise RuntimeError("Broker URL secret is empty")
    return pika.URLParameters(url)
