import os
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"{name} is required")
    return value


def database_port():
    value = required("AUTH_DB_PORT")
    if (
        not value.isascii()
        or not value.isdecimal()
        or len(value) > 5
        or not 1 <= int(value) <= 65535
    ):
        raise ImproperlyConfigured("AUTH_DB_PORT must be a port from 1 to 65535")
    return int(value)


def public_origin():
    value = required("AUTH_PUBLIC_ORIGIN")
    try:
        origin = urlsplit(value)
        if (
            origin.scheme == "https"
            and origin.hostname
            and not origin.username
            and "@" not in origin.netloc
            and not origin.query
            and not origin.fragment
            and origin.path in ("", "/")
            and not any(c.isspace() for c in value)
            and (origin.port is None or origin.port > 0)
            and value.rstrip("/") == f"https://{origin.netloc}"
        ):
            return value.rstrip("/")
    except ValueError:
        pass
    raise ImproperlyConfigured("AUTH_PUBLIC_ORIGIN must be an HTTPS origin")


def read_secret(path):
    path = Path(path)
    try:
        if not path.is_file() or (os.name == "posix" and path.stat().st_mode & 0o077):
            raise ImproperlyConfigured("Expected a private secret file")
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeError):
        raise ImproperlyConfigured("Cannot read secret file") from None
    if not value.strip():
        raise ImproperlyConfigured("Empty secret file")
    return value


def secret(name):
    try:
        return read_secret(required(name))
    except ImproperlyConfigured:
        raise ImproperlyConfigured(
            f"{name} must point to a readable, private, nonempty file"
        ) from None
