"""Typed, explicitly loaded platform configuration."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

__all__ = [
    "ConfigurationError",
    "PlatformSettings",
    "Secret",
    "load_secret",
]

_DURATION = re.compile(r"([0-9]+)(ms|s|m|h)\Z")
_HOST = re.compile(
    r"(?:[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)"
    r"(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?)*\Z"
)
_SECRET_NAME = re.compile(r"[A-Z][A-Z0-9_]*\Z")
_UNITS_MS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}
_ENVIRONMENTS = frozenset({"development", "lab", "test", "loadtest", "production"})
_MAX_SECRET_BYTES = 65_536


class ConfigurationError(ValueError):
    """One or more invalid settings, identified without including their values."""


@dataclass(frozen=True, repr=False)
class Secret:
    """A secret that must be explicitly revealed to its consumer."""

    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"


def load_secret(name: str, environ: Mapping[str, str] | None = None) -> Secret:
    """Load a named secret from its *_FILE setting, stripping one final newline.

    Plain ``name`` environment variables are intentionally ignored so secrets
    are always sourced through the documented ``*_FILE`` convention. When both
    ``name`` and ``{name}_FILE`` are present, the secret file takes precedence.
    """
    if not isinstance(name, str) or not _SECRET_NAME.fullmatch(name) or name.endswith("_FILE"):
        raise ConfigurationError(
            "Secret name must be an uppercase environment key without a _FILE suffix"
        )
    env = os.environ if environ is None else environ
    key = f"{name}_FILE"
    reference = env.get(key)
    if reference is None or not isinstance(reference, str) or not reference:
        raise ConfigurationError(f"{key} must reference an absolute secret file")
    if reference != reference.strip():
        raise ConfigurationError(f"{key} must reference an absolute secret file")
    try:
        path = Path(reference)
        if not path.is_absolute():
            raise ConfigurationError(f"{key} must reference an absolute secret file")
        with path.open("rb") as stream:
            data = stream.read(_MAX_SECRET_BYTES + 1)
        if len(data) > _MAX_SECRET_BYTES:
            raise ConfigurationError(f"{key} exceeds the secret file size limit")
        value = data.decode("utf-8")
    except ConfigurationError:
        raise
    except (OSError, UnicodeError, ValueError):
        raise ConfigurationError(f"{key} must reference a readable UTF-8 secret file") from None
    if value.endswith("\r\n"):
        value = value[:-2]
    elif value.endswith("\n"):
        value = value[:-1]
    if not value.strip() or "\x00" in value:
        raise ConfigurationError(f"{key} must contain a nonempty secret without NUL bytes")
    return Secret(value)


class _Reader:
    """Collect errors while parsing the effective environment."""

    def __init__(self, env: Mapping[str, str]) -> None:
        self.env = env
        self.errors: list[str] = []

    def text(self, key: str, default: str | None = None) -> str:
        if key not in self.env:
            if default is None:
                self.errors.append(f"{key} is required")
                return ""
            value = default
        else:
            value = self.env[key]
        if not isinstance(value, str) or not value or value != value.strip():
            self.errors.append(f"{key} must be a nonempty value without surrounding whitespace")
            return ""
        return value

    def port(self, key: str, default: str) -> int:
        value = self.text(key, default)
        if not value:
            return 0
        if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
            self.errors.append(f"{key} must be an integer from 1 to 65535")
            return 0
        return int(value)

    def duration(self, key: str, default: str) -> timedelta:
        value = self.text(key, default)
        if not value:
            return timedelta(0)
        match = _DURATION.fullmatch(value)
        if not match or len(match[1]) > 9 or int(match[1]) == 0:
            self.errors.append(f"{key} must be a positive duration using ms, s, m or h")
            return timedelta(0)
        try:
            return timedelta(milliseconds=int(match[1]) * _UNITS_MS[match[2]])
        except OverflowError:
            self.errors.append(f"{key} duration is too large")
            return timedelta(0)

    def host(self, key: str) -> str:
        value = self.text(key)
        if not value:
            return ""
        if not _HOST.fullmatch(value):
            self.errors.append(f"{key} must be a host name without a scheme or port")
        return value

    def url(self, key: str) -> str:
        value = self.text(key)
        if not value:
            return ""
        try:
            parsed = urlsplit(value)
            valid = (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and not parsed.netloc.endswith(":")
                and parsed.username is None
                and parsed.password is None
                and parsed.path in {"", "/"}
                and "?" not in value
                and "#" not in value
                and not any(c.isspace() for c in value)
                and (parsed.port is None or 1 <= parsed.port <= 65535)
            )
        except ValueError:
            valid = False
        if not valid:
            self.errors.append(f"{key} must be an HTTP(S) base URL without credentials or query")
            return value
        return value.rstrip("/")

    def boolean(self, key: str, default: str) -> bool:
        value = self.text(key, default)
        if not value:
            return False
        lowered = value.lower()
        if lowered not in {"true", "false"}:
            self.errors.append(f"{key} must be true or false")
            return False
        return lowered == "true"


@dataclass(frozen=True)
class PlatformSettings:
    """Validated shared settings. Load explicitly at service startup."""

    freight_env: str
    consul_url: str
    rabbitmq_host: str
    redis_host: str
    stub_port: int
    stub_internal_port: int
    check_interval: timedelta
    check_timeout: timedelta
    deregister_after: timedelta
    cache_enabled: bool

    @classmethod
    def load(cls, environ: Mapping[str, str] | None = None) -> Self:
        """Parse an effective environment mapping without modifying it."""
        reader = _Reader(dict(os.environ if environ is None else environ))
        environment = reader.text("FREIGHT_ENV", "development")
        if environment and environment not in _ENVIRONMENTS:
            allowed = ", ".join(sorted(_ENVIRONMENTS))
            reader.errors.append(f"FREIGHT_ENV must be one of: {allowed}")
        consul = reader.url("INFRA_CONSUL_URL")
        rabbit = reader.host("INFRA_RABBITMQ_HOST")
        redis = reader.host("INFRA_REDIS_HOST")
        port = reader.port("INFRA_STUB_PORT", "8000")
        internal = reader.port("INFRA_STUB_INTERNAL_PORT", "9000")
        interval = reader.duration("POLICY_CHECK_INTERVAL", "2s")
        timeout = reader.duration("POLICY_CHECK_TIMEOUT", "500ms")
        deregister = reader.duration("POLICY_DEREGISTER_AFTER", "30s")
        cache = reader.boolean("POLICY_CACHE_ENABLED", "true")
        if port and internal and port == internal:
            reader.errors.append("INFRA_STUB_PORT and INFRA_STUB_INTERNAL_PORT must differ")
        if interval and timeout and timeout >= interval:
            reader.errors.append("POLICY_CHECK_TIMEOUT must be shorter than POLICY_CHECK_INTERVAL")
        if interval and deregister and deregister <= interval:
            reader.errors.append("POLICY_DEREGISTER_AFTER must exceed POLICY_CHECK_INTERVAL")
        if reader.errors:
            raise ConfigurationError("; ".join(reader.errors))
        return cls(
            environment,
            consul,
            rabbit,
            redis,
            port,
            internal,
            interval,
            timeout,
            deregister,
            cache,
        )
