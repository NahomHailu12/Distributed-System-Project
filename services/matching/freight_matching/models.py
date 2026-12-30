from uuid import uuid4

from django.db import models
from django.utils import timezone

LOAD_STATUSES = ("OPEN", "AWARDED", "CANCELLED")
CANCEL_REASONS = ("SHIPPER", "HOLD_EXPIRED")
BIDDER_ROLES = ("TRUCK_OWNER", "BROKER")
BID_STATUSES = ("PLACED", "WON", "LOST")


class CurrencyField(models.CharField):
    def db_type(self, connection):
        return "char(3)"


class Load(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    shipper_id = models.UUIDField()
    origin = models.TextField()
    destination = models.TextField()
    weight_kg = models.DecimalField(max_digits=10, decimal_places=2)
    price_min_minor = models.BigIntegerField()
    price_max_minor = models.BigIntegerField()
    currency = CurrencyField(max_length=3, default="ETB")
    status = models.TextField(default="OPEN")
    cancel_reason = models.TextField(null=True)
    version = models.IntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "loads"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(weight_kg__gt=0), name="loads_weight_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(price_min_minor__gt=0), name="loads_price_min_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(price_max_minor__gte=models.F("price_min_minor")),
                name="loads_price_max_gte_min",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=LOAD_STATUSES), name="loads_status_valid"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(cancel_reason__isnull=True)
                    | models.Q(cancel_reason__in=CANCEL_REASONS)
                ),
                name="loads_cancel_reason_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["status", "-created_at", "id"],
                name="loads_open_list_idx",
            ),
            models.Index(
                fields=["shipper_id", "-created_at"],
                name="loads_shipper_created_idx",
            ),
        ]


class Bid(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    load = models.ForeignKey(Load, on_delete=models.RESTRICT)
    bidder_id = models.UUIDField()
    bidder_role = models.TextField()
    truck_owner_id = models.UUIDField()
    amount_minor = models.BigIntegerField()
    status = models.TextField(default="PLACED")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "bids"
        constraints = [
            models.UniqueConstraint(fields=["load", "bidder_id"], name="bids_load_bidder_unique"),
            models.CheckConstraint(
                condition=models.Q(amount_minor__gt=0), name="bids_amount_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(bidder_role__in=BIDDER_ROLES),
                name="bids_bidder_role_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=BID_STATUSES), name="bids_status_valid"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        bidder_role="TRUCK_OWNER",
                        truck_owner_id=models.F("bidder_id"),
                    )
                    | (
                        models.Q(bidder_role="BROKER")
                        & ~models.Q(truck_owner_id=models.F("bidder_id"))
                    )
                ),
                name="bids_owner_matches_role",
            ),
        ]
        indexes = [
            models.Index(fields=["load", "amount_minor"], name="bids_load_amount_idx"),
            models.Index(
                fields=["bidder_id", "-created_at"],
                name="bids_bidder_created_idx",
            ),
        ]


class Award(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    load = models.OneToOneField(Load, on_delete=models.PROTECT)
    bid = models.OneToOneField(Bid, on_delete=models.PROTECT)
    shipper_id = models.UUIDField()
    truck_owner_id = models.UUIDField()
    broker_id = models.UUIDField(null=True)
    amount_minor = models.BigIntegerField()
    currency = CurrencyField(max_length=3, default="ETB")
    awarded_by = models.UUIDField()
    awarded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "awards"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount_minor__gt=0), name="awards_amount_positive"
            ),
        ]
