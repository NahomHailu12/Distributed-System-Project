"""Create the four common PostgreSQL tables in each service database (LLD 3)."""

import django.utils.timezone
from django.db import migrations, models

COMMON_TABLES = """
CREATE TABLE idempotency_keys (
    actor_id uuid NOT NULL, key text NOT NULL,
    request_method text, request_path text, request_sha text NOT NULL,
    status_code integer, response jsonb, created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (actor_id, key)
);
CREATE TABLE processed_events (
    consumer text NOT NULL, event_id uuid NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, event_id)
);
CREATE TABLE audit_log (
    id bigserial PRIMARY KEY, occurred_at timestamptz NOT NULL DEFAULT now(),
    actor_id uuid, actor_role text, action text NOT NULL,
    resource_type text, resource_id text, outcome text NOT NULL,
    http_status integer, correlation_id text, detail jsonb
);
CREATE INDEX audit_resource_idx ON audit_log (resource_type, resource_id);
CREATE INDEX audit_occurred_idx ON audit_log (occurred_at);
"""


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="OutboxEvent",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("event_id", models.UUIDField(unique=True)),
                ("exchange", models.TextField()),
                ("routing_key", models.TextField()),
                ("payload", models.JSONField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("sent_at", models.DateTimeField(null=True)),
                ("attempts", models.IntegerField(default=0)),
            ],
            options={
                "db_table": "outbox",
                "indexes": [
                    models.Index(
                        fields=["id"], name="outbox_pending_idx", condition=models.Q(sent_at=None)
                    )
                ],
            },
        ),
        migrations.RunSQL(
            COMMON_TABLES,
            reverse_sql="DROP TABLE audit_log, processed_events, idempotency_keys;",
        ),
    ]
