import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models

from ..models import CurrencyField


class Migration(migrations.Migration):
    initial = True

    dependencies = [("freight_platform", "0002_forward_only")]

    operations = [
        migrations.CreateModel(
            name="Load",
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
                ("shipper_id", models.UUIDField()),
                ("origin", models.TextField()),
                ("destination", models.TextField()),
                ("weight_kg", models.DecimalField(decimal_places=2, max_digits=10)),
                ("price_min_minor", models.BigIntegerField()),
                ("price_max_minor", models.BigIntegerField()),
                ("currency", CurrencyField(default="ETB", max_length=3)),
                ("status", models.TextField(default="OPEN")),
                ("cancel_reason", models.TextField(null=True)),
                ("version", models.IntegerField(default=0)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "loads",
                "indexes": [
                    models.Index(
                        fields=["status", "-created_at", "id"],
                        name="loads_open_list_idx",
                    ),
                    models.Index(
                        fields=["shipper_id", "-created_at"],
                        name="loads_shipper_created_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("weight_kg__gt", 0)),
                        name="loads_weight_positive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("price_min_minor__gt", 0)),
                        name="loads_price_min_positive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("price_max_minor__gte", models.F("price_min_minor"))),
                        name="loads_price_max_gte_min",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ("OPEN", "AWARDED", "CANCELLED"))),
                        name="loads_status_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("cancel_reason__isnull", True))
                        | models.Q(("cancel_reason__in", ("SHIPPER", "HOLD_EXPIRED"))),
                        name="loads_cancel_reason_valid",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Bid",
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
                ("bidder_id", models.UUIDField()),
                ("bidder_role", models.TextField()),
                ("truck_owner_id", models.UUIDField()),
                ("amount_minor", models.BigIntegerField()),
                ("status", models.TextField(default="PLACED")),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "load",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.RESTRICT,
                        to="freight_matching.load",
                    ),
                ),
            ],
            options={
                "db_table": "bids",
                "indexes": [
                    models.Index(
                        fields=["load", "amount_minor"],
                        name="bids_load_amount_idx",
                    ),
                    models.Index(
                        fields=["bidder_id", "-created_at"],
                        name="bids_bidder_created_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("load", "bidder_id"),
                        name="bids_load_bidder_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("amount_minor__gt", 0)),
                        name="bids_amount_positive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("bidder_role__in", ("TRUCK_OWNER", "BROKER"))),
                        name="bids_bidder_role_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ("PLACED", "WON", "LOST"))),
                        name="bids_status_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("bidder_role", "TRUCK_OWNER"),
                            ("truck_owner_id", models.F("bidder_id")),
                        )
                        | (
                            models.Q(("bidder_role", "BROKER"))
                            & ~models.Q(("truck_owner_id", models.F("bidder_id")))
                        ),
                        name="bids_owner_matches_role",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="Award",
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
                ("shipper_id", models.UUIDField()),
                ("truck_owner_id", models.UUIDField()),
                ("broker_id", models.UUIDField(null=True)),
                ("amount_minor", models.BigIntegerField()),
                ("currency", CurrencyField(default="ETB", max_length=3)),
                ("awarded_by", models.UUIDField()),
                ("awarded_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "bid",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_matching.bid",
                    ),
                ),
                (
                    "load",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="freight_matching.load",
                    ),
                ),
            ],
            options={
                "db_table": "awards",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("amount_minor__gt", 0)),
                        name="awards_amount_positive",
                    ),
                ],
            },
        ),
    ]
