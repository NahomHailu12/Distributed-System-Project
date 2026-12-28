import uuid

import django.db.models.deletion
import django.db.models.functions.text
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [("freight_platform", "0002_forward_only")]

    operations = [
        migrations.CreateModel(
            name="ServiceClient",
            fields=[
                (
                    "client_id",
                    models.CharField(max_length=128, primary_key=True, serialize=False),
                ),
                ("secret_hash", models.TextField()),
                ("role", models.CharField(default="SERVICE", max_length=32)),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "service_clients",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("role", "SERVICE")),
                        name="clients_service_only",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="SigningKey",
            fields=[
                (
                    "kid",
                    models.CharField(max_length=64, primary_key=True, serialize=False),
                ),
                ("public_pem", models.TextField()),
                ("status", models.CharField(default="ACTIVE", max_length=16)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("retired_at", models.DateTimeField(null=True)),
            ],
            options={
                "db_table": "signing_keys",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("retired_at", None), ("status", "ACTIVE")),
                            models.Q(("retired_at__isnull", False), ("status", "RETIRED")),
                            _connector="OR",
                        ),
                        name="signing_key_status_valid",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("status", "ACTIVE")),
                        fields=("status",),
                        name="one_active_signing_key",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="User",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("username", models.CharField(max_length=150)),
                ("password_hash", models.TextField()),
                ("role", models.CharField(max_length=32)),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "users",
                "constraints": [
                    models.UniqueConstraint(
                        django.db.models.functions.text.Lower("username"),
                        name="users_username_lower_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "role__in",
                                [
                                    "ADMIN",
                                    "BROKER",
                                    "CUSTOMS_AGENT",
                                    "FINANCE_OFFICER",
                                    "SHIPPER",
                                    "TRUCK_OWNER",
                                ],
                            )
                        ),
                        name="users_role_valid",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="RefreshToken",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("session_id", models.UUIDField(db_index=True, default=uuid.uuid4)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField()),
                ("revoked_at", models.DateTimeField(null=True)),
                (
                    "replaced_by",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_auth.refreshtoken",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_auth.user",
                    ),
                ),
            ],
            options={
                "db_table": "refresh_tokens",
            },
        ),
        migrations.RunPython(migrations.RunPython.noop),
    ]
