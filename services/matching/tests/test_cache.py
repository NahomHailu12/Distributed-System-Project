"""Unit and optional Redis integration tests for M2 open-loads cache (LLD v0.2 §8.9)."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from freight_matching.cache import GENERATION_KEY, OpenLoadsCache, validate_pagination_params
from freight_platform.errors import PlatformError


class FakeRedis:
    """Minimal thread-safe in-memory Redis subset for OpenLoadsCache unit tests."""

    def __init__(self, *, fail_on=()):
        self._lock = threading.Lock()
        self._data = {}
        self._expiries = {}
        self.ttls = {}
        self.fail_on = set(fail_on)

    def _check_fail(self, op):
        if op in self.fail_on:
            raise OSError(f"Simulated Redis outage on {op}")

    def _purge_expired(self, key):
        exp = self._expiries.get(key)
        if exp is not None and time.monotonic() >= exp:
            self._data.pop(key, None)
            self._expiries.pop(key, None)

    def get(self, key):
        self._check_fail("get")
        with self._lock:
            self._purge_expired(key)
            return self._data.get(key)

    def set(self, key, value, *, nx=False, ex=None, px=None):
        self._check_fail("set")
        with self._lock:
            self._purge_expired(key)
            if nx and key in self._data:
                return False
            self._data[key] = str(value)
            if ex is not None:
                self._expiries[key] = time.monotonic() + ex
                self.ttls[key] = ex
            elif px is not None:
                self._expiries[key] = time.monotonic() + (px / 1000.0)
            return True

    def incr(self, key):
        self._check_fail("incr")
        with self._lock:
            current = int(self._data.get(key, "0"))
            current += 1
            self._data[key] = str(current)
            return current

    def eval(self, script, numkeys, key, token):
        self._check_fail("eval")
        with self._lock:
            self._purge_expired(key)
            if self._data.get(key) == token:
                del self._data[key]
                self._expiries.pop(key, None)
                return 1
            return 0


@pytest.mark.req("FR-02")
def test_cache_miss_hit_ttl_and_key_separation():
    redis = FakeRedis()
    cache = OpenLoadsCache(client=redis, enabled=True, ttl_seconds=5)
    calls = []

    def loader(tag):
        def _load():
            calls.append(tag)
            return {"items": [{"tag": tag}], "nextCursor": None}

        return _load

    first = cache.get_or_build(limit=20, cursor=None, loader=loader("p20"))
    second = cache.get_or_build(limit=20, cursor=None, loader=loader("p20-dup"))
    other_limit = cache.get_or_build(limit=5, cursor=None, loader=loader("p5"))
    other_cursor = cache.get_or_build(limit=20, cursor="abc", loader=loader("p20-abc"))

    assert first == second == {"items": [{"tag": "p20"}], "nextCursor": None}
    assert other_limit == {"items": [{"tag": "p5"}], "nextCursor": None}
    assert other_cursor == {"items": [{"tag": "p20-abc"}], "nextCursor": None}
    assert calls == ["p20", "p5", "p20-abc"]
    assert redis.ttls[OpenLoadsCache.make_cache_key("0", 20, None)] == 5
    assert redis.ttls[OpenLoadsCache.make_cache_key("0", 5, None)] == 5
    assert redis.ttls[OpenLoadsCache.make_cache_key("0", 20, "abc")] == 5


@pytest.mark.req("FR-02")
def test_cache_invalidation_advances_generation():
    redis = FakeRedis()
    cache = OpenLoadsCache(client=redis, enabled=True, ttl_seconds=5)
    counter = [0]

    def loader():
        counter[0] += 1
        return {"items": [{"n": counter[0]}], "nextCursor": None}

    assert cache.get_or_build(limit=20, cursor=None, loader=loader)["items"] == [{"n": 1}]
    assert cache.get_or_build(limit=20, cursor=None, loader=loader)["items"] == [{"n": 1}]
    cache.invalidate()
    assert redis.get(GENERATION_KEY) == "1"
    assert cache.get_or_build(limit=20, cursor=None, loader=loader)["items"] == [{"n": 2}]
    assert counter[0] == 2


@pytest.mark.req("FR-02")
def test_cache_stampede_fifty_parallel_misses_rebuild_once():
    redis = FakeRedis()
    cache = OpenLoadsCache(
        client=redis,
        enabled=True,
        ttl_seconds=5,
        wait_timeout_s=0.5,
        poll_interval_s=0.005,
    )
    lock = threading.Lock()
    rebuilds = [0]
    barrier = threading.Barrier(50)

    def loader():
        time.sleep(0.05)
        with lock:
            rebuilds[0] += 1
        return {"items": [{"rebuilt": True}], "nextCursor": None}

    def call(_):
        barrier.wait(timeout=10)
        return cache.get_or_build(limit=20, cursor=None, loader=loader)

    with ThreadPoolExecutor(max_workers=50) as pool:
        results = list(pool.map(call, range(50)))

    assert all(r == {"items": [{"rebuilt": True}], "nextCursor": None} for r in results)
    assert rebuilds[0] == 1


@pytest.mark.req("FR-02")
@pytest.mark.parametrize("fail_op", ["get", "set", "incr"])
def test_cache_redis_failure_falls_back_gracefully(fail_op):
    redis = FakeRedis(fail_on={fail_op})
    cache = OpenLoadsCache(client=redis, enabled=True, ttl_seconds=5)
    result = cache.get_or_build(
        limit=20,
        cursor=None,
        loader=lambda: {"items": [{"source": "db"}], "nextCursor": None},
    )
    assert result == {"items": [{"source": "db"}], "nextCursor": None}
    cache.invalidate()  # Must not raise even when Redis is down.


@pytest.mark.req("FR-02")
def test_cache_disabled_skips_redis_completely():
    redis = FakeRedis(fail_on={"get", "set", "incr"})
    cache = OpenLoadsCache(client=redis, enabled=False, ttl_seconds=5)
    calls = [0]

    def loader():
        calls[0] += 1
        return {"items": [{"n": calls[0]}], "nextCursor": None}

    assert cache.get_or_build(limit=20, cursor=None, loader=loader)["items"] == [{"n": 1}]
    assert cache.get_or_build(limit=20, cursor=None, loader=loader)["items"] == [{"n": 2}]
    cache.invalidate()


@pytest.mark.req("FR-02")
def test_validate_pagination_params_rejects_bad_inputs():
    from django.db import models

    pk_field = models.UUIDField()
    assert validate_pagination_params("20", None, pk_field) == (20, None)
    for bad_limit in (0, 101, -1, True, "abc"):
        with pytest.raises(PlatformError) as exc:
            validate_pagination_params(bad_limit, None, pk_field)
        assert exc.value.status_code == 400
    with pytest.raises(PlatformError) as exc:
        validate_pagination_params(20, "not-a-valid-cursor", pk_field)
    assert exc.value.status_code == 400 and exc.value.code == "INVALID_CURSOR"


@pytest.mark.req("FR-02")
def test_cache_live_redis_integration():
    url = os.getenv("FREIGHT_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set FREIGHT_TEST_REDIS_URL to run live Redis cache tests")
    import redis

    client = redis.Redis.from_url(
        url, socket_connect_timeout=1, socket_timeout=1, decode_responses=True
    )
    client.ping()
    cache = OpenLoadsCache(client=client, enabled=True, ttl_seconds=5)
    cache.invalidate()
    calls = [0]

    def loader():
        calls[0] += 1
        return {"items": [{"live": calls[0]}], "nextCursor": None}

    first = cache.get_or_build(limit=20, cursor=None, loader=loader)
    second = cache.get_or_build(limit=20, cursor=None, loader=loader)
    assert first == second == {"items": [{"live": 1}], "nextCursor": None}
    assert calls[0] == 1
    cache.invalidate()
    third = cache.get_or_build(limit=20, cursor=None, loader=loader)
    assert third == {"items": [{"live": 2}], "nextCursor": None}
