"""Per-worker verification and bounded caching of successful user identities."""

from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from time import time
from uuid import UUID

from freight_platform.errors import PlatformError
from freight_platform.jwt import TokenVerifier


def invalid_token():
    return PlatformError("INVALID_TOKEN", "Invalid access token", 401)


class KeyLookup:
    """Capture the exact public key selected by the shared verifier for this request."""

    def __init__(self, keys):
        self.keys = keys

    def key(self, kid):
        self.kid = kid
        self.selected = self.keys.key(kid)
        return self.selected


class UserVerifier:
    def __init__(self, keys, *, capacity=10_000, clock=time):
        if not 1 <= capacity <= 10_000:
            raise ValueError("Invalid token cache capacity")
        self.keys = keys
        self.capacity = capacity
        self.clock = clock
        self.entries = OrderedDict()
        self.lock = Lock()

    def verify(self, token):
        if not token or len(token) > 16384 or not token.isascii():
            raise invalid_token()
        digest = sha256(token.encode("ascii")).digest()
        with self.lock:
            entry = self.entries.get(digest)
            if entry:
                expires, kid, key, identity = entry
                if expires > self.clock():
                    self.entries.move_to_end(digest)
                else:
                    del self.entries[digest]
                    entry = None

        # A JWKS refresh can remove or replace a key. Never hold our lock during I/O.
        if entry:
            try:
                if self.keys.key(kid) is key:
                    return identity
            except PlatformError:
                self.evict(digest, entry)
                raise
            self.evict(digest, entry)

        # Remember the key used by the verifier, even if another thread refreshes
        # the JWKS between verification and the cache write.
        lookup = KeyLookup(self.keys)
        claims = TokenVerifier(lookup, audience="freight-api").verify(token)
        if claims["aud"] != "freight-api" or claims["roles"][0] == "SERVICE":
            raise invalid_token()
        try:
            identity = (str(UUID(claims["sub"])), claims["roles"][0])
        except ValueError:
            raise invalid_token() from None

        expires = claims["exp"]
        if type(expires) is not int:
            raise invalid_token()
        # The shared verifier permits five seconds of clock skew. Never cache that grace period.
        if expires <= self.clock():
            return identity
        with self.lock:
            self.entries[digest] = (expires, lookup.kid, lookup.selected, identity)
            self.entries.move_to_end(digest)
            if len(self.entries) > self.capacity:
                self.entries.popitem(last=False)
        return identity

    def evict(self, digest, entry):
        # A concurrent verification may already have replaced this entry.
        with self.lock:
            if self.entries.get(digest) is entry:
                del self.entries[digest]
