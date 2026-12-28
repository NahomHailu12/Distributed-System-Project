from uuid import uuid4

from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone
from freight_platform.jwt import ROLES

USER_ROLES = sorted(ROLES - {"SERVICE"})


class User(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    username = models.CharField(max_length=150)
    password_hash = models.TextField()
    role = models.CharField(max_length=32)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    @property
    def is_authenticated(self):
        return self.active

    class Meta:
        db_table = "users"
        constraints = [
            models.UniqueConstraint(Lower("username"), name="users_username_lower_unique"),
            models.CheckConstraint(
                condition=models.Q(role__in=USER_ROLES), name="users_role_valid"
            ),
        ]


class ServiceClient(models.Model):
    client_id = models.CharField(max_length=128, primary_key=True)
    secret_hash = models.TextField()
    role = models.CharField(max_length=32, default="SERVICE")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "service_clients"
        constraints = [
            models.CheckConstraint(condition=models.Q(role="SERVICE"), name="clients_service_only")
        ]


class SigningKey(models.Model):
    kid = models.CharField(max_length=64, primary_key=True)
    public_pem = models.TextField()
    status = models.CharField(max_length=16, default="ACTIVE")
    created_at = models.DateTimeField(default=timezone.now)
    retired_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "signing_keys"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status="ACTIVE", retired_at=None)
                | models.Q(status="RETIRED", retired_at__isnull=False),
                name="signing_key_status_valid",
            ),
            models.UniqueConstraint(
                fields=["status"],
                condition=models.Q(status="ACTIVE"),
                name="one_active_signing_key",
            ),
        ]


class RefreshToken(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT)
    token_hash = models.CharField(max_length=64, unique=True)
    session_id = models.UUIDField(default=uuid4, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True)
    replaced_by = models.OneToOneField("self", on_delete=models.PROTECT, null=True)

    class Meta:
        db_table = "refresh_tokens"
