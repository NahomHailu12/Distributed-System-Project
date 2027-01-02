import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from freight_platform.config import ConfigurationError, load_secret


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"{name} is required")
    return value


def _parse_port(value, name):
    if (
        not value.isascii()
        or not value.isdecimal()
        or len(value) > 5
        or not 1 <= int(value) <= 65535
    ):
        raise ImproperlyConfigured(f"{name} must be a port from 1 to 65535")
    return int(value)


def database_port():
    return _parse_port(required("MATCHING_DB_PORT"), "MATCHING_DB_PORT")


def optional_port(name, default):
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    return _parse_port(value, name)


def optional_positive_int(name, default):
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ImproperlyConfigured(f"{name} must be a positive integer")
    return int(value)


def cache_enabled():
    value = os.environ.get("POLICY_CACHE_ENABLED", "true").strip().lower()
    if value not in {"true", "false"}:
        raise ImproperlyConfigured("POLICY_CACHE_ENABLED must be true or false")
    return value == "true"


def read_secret(path):
    path = Path(path)
    try:
        if not path.is_file() or (os.name == "posix" and path.stat().st_mode & 0o077):
            raise ImproperlyConfigured("Expected a private secret file")
        return load_secret("MATCHING_SECRET", {"MATCHING_SECRET_FILE": str(path)}).reveal()
    except (OSError, ConfigurationError):
        raise ImproperlyConfigured("Cannot read secret file") from None


def secret(name):
    try:
        return read_secret(required(name))
    except ImproperlyConfigured:
        raise ImproperlyConfigured(
            f"{name} must point to a readable, private, nonempty file"
        ) from None
