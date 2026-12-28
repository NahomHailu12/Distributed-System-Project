from datetime import timedelta
from uuid import uuid4

from django.db import models
from django.db.models.functions import Now
from django.utils import timezone
from freight_platform.jwt import ROLES

USER_ROLES = sorted(ROLES - {"SERVICE"})


class UsernameField(models.TextField):
    def db_type(self, connection):
        return "citext"


class User(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    username = UsernameField(unique=True)
    password_hash = models.TextField()
    role = models.TextField()
    is_active = models.BooleanField(default=True, db_default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_authenticated(self):
        return self.is_active

    class Meta:
        db_table = "users"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=USER_ROLES), name="users_role_valid"
            ),
        ]


class ServiceClient(models.Model):
    client_id = models.TextField(primary_key=True)
    secret_hash = models.TextField()
    role = models.TextField(default="SERVICE")
    is_active = models.BooleanField(default=True, db_default=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "service_clients"
        constraints = [
            models.CheckConstraint(condition=models.Q(role="SERVICE"), name="clients_service_only")
        ]


class SigningKey(models.Model):
    kid = models.TextField(primary_key=True)
    public_pem = models.TextField()
    status = models.TextField(default="ACTIVE")
    created_at = models.DateTimeField(default=timezone.now)
    retire_after = models.DateTimeField(null=True)

    class Meta:
        db_table = "signing_keys"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["ACTIVE", "RETIRING", "RETIRED"]),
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
    token_hash = models.TextField(unique=True)
    session_id = models.UUIDField(default=uuid4, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(db_default=Now() + timedelta(days=7))
    revoked_at = models.DateTimeField(null=True)
    replaced_by = models.OneToOneField(
        "self", on_delete=models.PROTECT, null=True, db_column="replaced_by"
    )

    class Meta:
        db_table = "refresh_tokens"
