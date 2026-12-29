"""Prepare private lab material without rotating existing credentials."""

import os
import secrets

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from prepare_core import DIRECTORY, password, protect


def main():
    if os.getenv("FREIGHT_ENV") not in {"lab", "test"}:
        raise SystemExit("Set FREIGHT_ENV=lab or test to prepare synthetic credentials")
    previous = os.umask(0o077)
    try:
        protect(DIRECTORY, 0o700)
        for name in ("auth_django", "auth_db"):
            path = DIRECTORY / f"{name}.secret"
            if path.exists() or path.is_symlink():
                protect(path, 0o600)
            password(name)
            protect(path, 0o600)
        key = DIRECTORY / "auth_issuer.pem"
        if not key.exists():
            private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            with key.open("xb") as stream:
                stream.write(
                    private.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                )
        protect(key, 0o600)
        if key.samefile(DIRECTORY / "gateway.key"):
            raise SystemExit("Use a separate Auth signing key")
        private = serialization.load_pem_private_key(key.read_bytes(), password=None)
        if not isinstance(private, rsa.RSAPrivateKey) or private.key_size < 2048:
            raise SystemExit("Expected a private RSA key of at least 2048 bits")
        public = DIRECTORY / "auth_issuer.pub"
        if public.exists() or public.is_symlink():
            protect(public, 0o600)
        public.write_bytes(
            private.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        protect(public, 0o600)
        directory = DIRECTORY.parent / "auth-seed"
        directory.mkdir(mode=0o700, exist_ok=True)
        protect(directory, 0o700)
        for name in (
            "shipper",
            "truck_owner",
            "broker",
            "customs",
            "finance",
            "admin",
            "matching-service",
            "escrow-service",
            "shipment-event-service",
        ):
            path = directory / f"{name}.secret"
            if not path.exists():
                with path.open("x") as stream:
                    stream.write(secrets.token_urlsafe(32))
            protect(path, 0o600)
    finally:
        os.umask(previous)


if __name__ == "__main__":
    main()
