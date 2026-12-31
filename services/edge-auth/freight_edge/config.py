"""Trusted service addresses are supplied by deployment, never by request headers."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit


def endpoint(name, path):
    value = os.environ[name]
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.path != path
        or url.query
        or url.fragment
        or any(c.isspace() for c in value)
        or url.port == 0
    ):
        raise ValueError(f"Invalid {name}")
    return value


@dataclass(frozen=True)
class Config:
    jwks_url: str
    consul_url: str

    @classmethod
    def load(cls):
        jwks = endpoint("FREIGHT_JWKS_URL", "/.well-known/jwks.json")
        if urlsplit(jwks).hostname == "edge-auth":
            raise ValueError("FREIGHT_JWKS_URL must point to the issuer")
        return cls(jwks, endpoint("INFRA_CONSUL_URL", ""))
