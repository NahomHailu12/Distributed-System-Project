from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import jwt
from django.utils import timezone
from freight_platform.errors import PlatformError

from .keys import active_issuer
from .models import RefreshToken, User

ACCESS_SECONDS = 15 * 60
REFRESH_LIFETIME = timedelta(days=7)


def token_hash(raw):
    return sha256(raw.encode("ascii")).hexdigest()


def issue(user, previous=None):
    """Issue inside the caller's audit transaction, with the prior row locked."""
    private_key, kid = active_issuer()
    now = timezone.now()
    issued_at = int(now.timestamp())
    access = jwt.encode(
        {
            "iss": "freight-auth",
            "aud": "freight-api",
            "sub": str(user.pk),
            "roles": [user.role],
            "iat": issued_at,
            "exp": issued_at + ACCESS_SECONDS,
            "jti": str(uuid4()),
        },
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )
    raw = token_urlsafe(32)
    replacement = RefreshToken.objects.create(
        user=user,
        token_hash=token_hash(raw),
        expires_at=now + REFRESH_LIFETIME,
        session_id=previous.session_id if previous else uuid4(),
    )
    if previous:
        previous.revoked_at = now
        previous.replaced_by = replacement
        previous.save(update_fields=["revoked_at", "replaced_by"])
    return {
        "accessToken": access,
        "expiresIn": ACCESS_SECONDS,
        "refreshToken": raw,
    }


def rotate(raw):
    # Acquire locks in the same order as logout. The user lock also serializes
    # revocation with a refresh presented using a different link in the chain.
    digest = token_hash(raw)
    user = (
        User.objects.select_for_update(of=("self",))
        .filter(refreshtoken__token_hash=digest, is_active=True)
        .first()
    )
    previous = RefreshToken.objects.select_for_update().filter(user=user, token_hash=digest).first()
    if previous is None or previous.revoked_at is not None or previous.expires_at <= timezone.now():
        raise PlatformError("INVALID_REFRESH_TOKEN", "Invalid refresh token", 401)
    return user, issue(user, previous)
