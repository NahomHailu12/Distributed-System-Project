"""Store original resource_id on idempotency_keys for REPLAY audit rows (LLD 2.5, 3)."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("freight_platform", "0002_forward_only")]
    operations = [
        migrations.RunSQL("ALTER TABLE idempotency_keys ADD COLUMN resource_id text;"),
    ]
