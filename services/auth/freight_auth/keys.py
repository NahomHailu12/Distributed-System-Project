from hashlib import sha256

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey, RSAPublicKey
from django.core.exceptions import ImproperlyConfigured
from freight_platform.errors import PlatformError
from freight_platform.jwt import TokenVerifier

from .config import secret


def _kid(public_key):
    der = public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return sha256(der).hexdigest()


def issuer_key():
    try:
        private = serialization.load_pem_private_key(
            secret("AUTH_SIGNING_KEY_FILE").encode(), password=None
        )
        if not isinstance(private, RSAPrivateKey) or private.key_size < 2048:
            raise ValueError
    except (ImproperlyConfigured, TypeError, ValueError):
        raise PlatformError("AUTH_KEYS_UNAVAILABLE", "Signing key unavailable", 503) from None
    public = private.public_key()
    pem = public.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")
    return private, _kid(public), pem


def active_issuer():
    from .models import SigningKey

    private, kid, pem = issuer_key()
    if not SigningKey.objects.filter(kid=kid, public_pem=pem, status="ACTIVE").exists():
        raise PlatformError("AUTH_KEYS_UNAVAILABLE", "Signing key unavailable", 503)
    return private, kid


def public_key(record):
    try:
        public = serialization.load_pem_public_key(record.public_pem.encode())
        if not isinstance(public, RSAPublicKey) or _kid(public) != record.kid:
            raise ValueError
    except (TypeError, ValueError):
        raise PlatformError("AUTH_KEYS_UNAVAILABLE", "Verification key unavailable", 503) from None
    return public


class ActivePublicKeys:
    """Resolve the current public key locally, without a network or a private key."""

    def key(self, kid):
        from .models import SigningKey

        record = SigningKey.objects.filter(status="ACTIVE").first()
        if not record:
            raise PlatformError("AUTH_KEYS_UNAVAILABLE", "Verification key unavailable", 503)
        if record.kid != kid:
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        return public_key(record)


verifier = TokenVerifier(ActivePublicKeys(), audience="freight-api")
