import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ImproperlyConfigured(f"{name} is required")
    return value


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
