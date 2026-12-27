"""RS256 verification and rotation-aware JWKS caching (LLD 4.2, 8.5)."""

import json
from collections.abc import Callable
from threading import Event, Lock
from time import monotonic
from urllib.request import urlopen

import jwt

from freight_platform.errors import PlatformError

ROLES = frozenset(
    {"SHIPPER", "TRUCK_OWNER", "BROKER", "CUSTOMS_AGENT", "FINANCE_OFFICER", "ADMIN", "SERVICE"}
)
REFRESH_INTERVAL = 30


def _fetch_jwks(url: str) -> dict:
    with urlopen(url, timeout=3) as response:
        body = response.read(1_048_577)
    if len(body) > 1_048_576:
        raise ValueError("JWKS response too large")
    return json.loads(body)


def _invalid():
    return PlatformError("INVALID_TOKEN", "Invalid access token", 401)


def _unavailable(code):
    return PlatformError(code, "Authentication service unavailable", 503)


class JwksCache:
    """Refresh on an unknown kid at most once per 30 s. Keep known keys on outage."""

    def __init__(
        self,
        url: str,
        *,
        fetch: Callable = _fetch_jwks,
        clock: Callable = monotonic,
        unavailable_code: str = "AUTH_KEYS_UNAVAILABLE",
    ):
        if unavailable_code not in {"AUTH_KEYS_UNAVAILABLE", "AUTH_UNAVAILABLE"}:
            raise ValueError("Invalid authentication error code")
        self.unavailable_code = unavailable_code
        self.url = url
        self.fetch = fetch
        self.clock = clock
        self._lock = Lock()
        self._refreshing = None
        self._keys = {}
        self._last_attempt = None
        self._last_success = None
        self._failed = False

    def age_seconds(self) -> float | None:
        """Age of the last successful JWKS refresh, or None before the first."""
        with self._lock:
            if self._last_success is None:
                return None
            return max(0, self.clock() - self._last_success)

    def _refresh(self, *, wait: bool = False):
        """Share one refresh without holding the cache lock during network I/O."""
        with self._lock:
            now = self.clock()
            pending = self._refreshing
            owner = pending is None
            if (
                owner
                and self._last_attempt is not None
                and now - self._last_attempt < REFRESH_INTERVAL
            ):
                return False
            if owner:
                pending = self._refreshing = Event()
                self._last_attempt = now
        if not owner:
            if wait:
                pending.wait()
            return False
        try:
            document = self.fetch(self.url)
            if not isinstance(document["keys"], list):
                raise ValueError("Invalid JWKS")
            keys = {}
            for item in document["keys"]:
                if not isinstance(item, dict):
                    raise ValueError("Invalid JWKS")
                if item.get("kty") != "RSA" or item.get("use", "sig") != "sig":
                    continue
                if item.get("alg", "RS256") != "RS256" or "d" in item:
                    continue
                key_id = item.get("kid")
                if not isinstance(key_id, str) or not key_id or key_id in keys:
                    raise ValueError("Invalid JWKS key ID")
                keys[key_id] = jwt.PyJWK.from_dict(item, algorithm="RS256").key
        except Exception:
            with self._lock:
                # Never replace a working cache with a failed or malformed response.
                self._failed = True
        else:
            with self._lock:
                self._keys = keys
                self._last_success = self.clock()
                self._failed = False
        finally:
            with self._lock:
                self._refreshing = None
                pending.set()
        return True

    def initialize(self, *, attempts: int = 3, retry_delay: float = 30, sleep=None) -> bool:
        """Warm the cache at service startup. Return False if no usable keys were loaded."""
        if attempts < 1 or retry_delay < 0:
            raise ValueError("Invalid JWKS initialization retry policy")
        if sleep is None:
            from time import sleep

        for attempt in range(attempts):
            self._refresh(wait=True)
            with self._lock:
                if self._keys and not self._failed:
                    return True
            if attempt + 1 < attempts:
                sleep(max(retry_delay, REFRESH_INTERVAL))
        return False

    def key(self, kid: str):
        with self._lock:
            if kid in self._keys:
                return self._keys[kid]
        self._refresh(wait=True)
        with self._lock:
            if kid in self._keys:
                return self._keys[kid]
            if self._failed or not self._keys:
                raise _unavailable(self.unavailable_code)
            raise _invalid()


class TokenVerifier:
    """Verify a bearer token for one listener's audience. Claims are never logged."""

    def __init__(self, cache: JwksCache, *, audience: str, issuer: str = "freight-auth"):
        self.cache = cache
        self.audience = audience
        self.issuer = issuer

    def verify(self, token: str) -> dict:
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise _invalid()
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise _invalid() from None
        kid = header.get("kid")
        if (
            header.get("alg") != "RS256"
            or not isinstance(kid, str)
            or not 1 <= len(kid) <= 256
            or any(name in header for name in ("jku", "jwk", "x5u", "x5c", "crit"))
        ):
            raise _invalid()
        key = self.cache.key(kid)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=5,
                options={"require": ["iss", "aud", "sub", "roles", "iat", "exp", "jti"]},
            )
            roles = claims["roles"]
            if (
                not isinstance(claims["sub"], str)
                or not claims["sub"]
                or not isinstance(claims["jti"], str)
                or not claims["jti"]
                or not isinstance(roles, list)
                or len(roles) != 1
                or not isinstance(roles[0], str)
                or roles[0] not in ROLES
            ):
                raise ValueError("Invalid claims")
        except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
            raise _invalid() from None
        return claims
