"""RS256 and JWKS rotation tests."""

import json
import time

import pytest
from freight_platform.errors import PlatformError

jwt = pytest.importorskip("jwt")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
platform_jwt = pytest.importorskip("freight_platform.jwt")
JwksCache = platform_jwt.JwksCache
TokenVerifier = platform_jwt.TokenVerifier


@pytest.fixture(scope="module")
def keys():
    from jwt.algorithms import RSAAlgorithm

    result = []
    for kid in ("first", "second"):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
        result.append((private, public | {"kid": kid, "alg": "RS256", "use": "sig"}))
    return result


def token(key, kid="first", **changes):
    now = int(time.time())
    claims = {
        "iss": "freight-auth",
        "aud": "freight-api",
        "sub": "user",
        "roles": ["SHIPPER"],
        "iat": now,
        "exp": now + 300,
        "jti": "id",
    }
    return jwt.encode(claims | changes, key, algorithm="RS256", headers={"kid": kid})


def test_rotation_throttle_and_outage(keys):
    clock = [0]
    document = [{"keys": [keys[0][1]]}]
    calls = []

    def fetch(url):
        calls.append(url)
        if isinstance(document[0], Exception):
            raise document[0]
        return document[0]

    verifier = TokenVerifier(
        JwksCache("http://auth/jwks", fetch=fetch, clock=lambda: clock[0]), audience="freight-api"
    )
    assert verifier.cache.age_seconds() is None
    first, second = token(keys[0][0]), token(keys[1][0], "second")
    assert verifier.verify(first)["roles"] == ["SHIPPER"]
    document[0] = {"keys": [keys[1][1]]}
    with pytest.raises(PlatformError) as exc:
        verifier.verify(second)
    assert exc.value.status_code == 401 and len(calls) == 1
    clock[0] = 30
    assert verifier.cache.age_seconds() == 30
    assert verifier.verify(second)["sub"] == "user"
    assert verifier.cache.age_seconds() == 0
    document[0] = OSError("offline")
    clock[0] = 60
    with pytest.raises(PlatformError) as exc:
        verifier.verify(first)
    assert exc.value.status_code == 503
    assert verifier.verify(second)["sub"] == "user"
    assert len(calls) == 3


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "other"},
        {"aud": "freight-internal"},
        {"exp": 1},
        {"roles": []},
        {"roles": ["ADMIN", "SHIPPER"]},
        {"sub": ""},
        {"jti": ""},
    ],
)
def test_invalid_claims(keys, changes):
    verifier = TokenVerifier(
        JwksCache("unused", fetch=lambda _: {"keys": [keys[0][1]]}), audience="freight-api"
    )
    with pytest.raises(PlatformError) as exc:
        verifier.verify(token(keys[0][0], **changes))
    assert exc.value.status_code == 401


def test_invalid_signature_algorithm_and_header(keys):
    verifier = TokenVerifier(
        JwksCache("unused", fetch=lambda _: {"keys": [keys[0][1]]}), audience="freight-api"
    )
    forged = token(keys[1][0])
    unsigned = jwt.encode({"sub": "user"}, "", algorithm="none", headers={"kid": "first"})
    supplied = jwt.encode(
        {"sub": "user"},
        keys[0][0],
        algorithm="RS256",
        headers={"kid": "first", "jku": "http://attacker"},
    )
    for value in (forged, unsigned, supplied, "malformed"):
        with pytest.raises(PlatformError) as exc:
            verifier.verify(value)
        assert exc.value.status_code == 401


def test_initial_jwks_failure_is_closed(keys):
    def fail(_):
        raise OSError("offline")

    verifier = TokenVerifier(JwksCache("unused", fetch=fail), audience="freight-api")
    with pytest.raises(PlatformError) as exc:
        verifier.verify(token(keys[0][0]))
    assert exc.value.status_code == 503


def test_empty_jwks_retires_cached_keys(keys):
    clock = [0]
    document = [{"keys": [keys[0][1]]}]
    cache = JwksCache("unused", fetch=lambda _: document[0], clock=lambda: clock[0])
    verifier = TokenVerifier(cache, audience="freight-api")
    first = token(keys[0][0])
    assert verifier.verify(first)
    clock[0] = 30
    document[0] = {"keys": []}
    with pytest.raises(PlatformError):
        verifier.verify(token(keys[1][0], "second"))
    with pytest.raises(PlatformError):
        verifier.verify(first)


def test_hs256_rejected_and_expiry_leeway(keys, monkeypatch):
    from datetime import UTC, datetime

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(1_700_000_000, tz=tz or UTC)

    monkeypatch.setattr(jwt.api_jwt, "datetime", FixedDatetime)
    verifier = TokenVerifier(
        JwksCache("unused", fetch=lambda _: {"keys": [keys[0][1]]}), audience="freight-api"
    )
    forged = jwt.encode({"sub": "user"}, "a" * 32, algorithm="HS256", headers={"kid": "first"})
    with pytest.raises(PlatformError) as exc:
        verifier.verify(forged)
    assert (exc.value.status_code, exc.value.code) == (401, "INVALID_TOKEN")
    for offset, accepted in [(-6, False), (-5, False), (-4, True), (0, True)]:
        value = token(keys[0][0], iat=1_699_999_900, exp=1_700_000_000 + offset)
        if accepted:
            assert verifier.verify(value)["sub"] == "user"
        else:
            with pytest.raises(PlatformError) as exc:
                verifier.verify(value)
            assert exc.value.status_code == 401


@pytest.mark.parametrize("code", ["AUTH_KEYS_UNAVAILABLE", "AUTH_UNAVAILABLE"])
def test_empty_cache_error_contract(keys, code):
    def fail(_):
        raise OSError("offline")

    cache = JwksCache("unused", fetch=fail, unavailable_code=code)
    verifier = TokenVerifier(cache, audience="freight-api")
    with pytest.raises(PlatformError) as exc:
        verifier.verify(token(keys[0][0]))
    assert (exc.value.status_code, exc.value.code) == (503, code)
