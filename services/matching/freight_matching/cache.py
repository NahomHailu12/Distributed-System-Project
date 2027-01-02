"""Redis cache for the public M2 open-loads list (LLD v0.2 §5.2, §5.3, §8.9, §9.2).

Design:
- Caches only the public open-loads projection (never mine=true or non-OPEN statuses).
- Keys follow ``loads:open:<gen>:<limit>:<cursor>`` with TTL 5 s by default.
- Invalidation increments ``loads:open:gen`` (O(1), race-free with in-flight rebuilds).
- Stampede protection uses a short ``SET NX`` lock with safe compare-and-delete release.
- Any Redis failure falls back gracefully to PostgreSQL so M2 stays available.
"""

import json
import logging
import threading
import time
from uuid import uuid4

from freight_platform.errors import PlatformError
from freight_platform.pagination import decode_cursor

logger = logging.getLogger(__name__)

GENERATION_KEY = "loads:open:gen"
_KEY_PREFIX = "loads:open"
_LOCK_PREFIX = "loads:open:lock"
_RELEASE_LOCK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def validate_pagination_params(limit, cursor, pk_field):
    """Validate M2 limit and cursor before consulting Redis."""
    try:
        if isinstance(limit, bool) or not isinstance(limit, str | int):
            raise ValueError
        parsed_limit = int(limit)
        if not 1 <= parsed_limit <= 100:
            raise ValueError
    except (ValueError, TypeError):
        raise PlatformError("VALIDATION_ERROR", "Limit must be between 1 and 100", 400) from None
    if cursor is not None:
        decode_cursor(cursor, pk_field)
    return parsed_limit, cursor


def _redis_errors():
    try:
        from redis.exceptions import RedisError
    except ImportError:
        return (OSError, TimeoutError)
    return (RedisError, OSError, TimeoutError)


class OpenLoadsCache:
    """Thread-safe Redis read-through cache for M2 public open-loads queries."""

    def __init__(
        self,
        *,
        client=None,
        enabled=True,
        ttl_seconds=5,
        lock_ttl_ms=2000,
        wait_timeout_s=0.2,
        poll_interval_s=0.015,
    ):
        self._client = client
        self._enabled = bool(enabled)
        self._ttl_seconds = ttl_seconds
        self._lock_ttl_ms = lock_ttl_ms
        self._wait_timeout_s = wait_timeout_s
        self._poll_interval_s = poll_interval_s

    @property
    def enabled(self):
        return self._enabled and self._client is not None

    def _generation(self):
        raw = self._client.get(GENERATION_KEY)
        if raw is None:
            return "0"
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)

    @staticmethod
    def make_cache_key(gen, limit, cursor):
        cursor_part = cursor if cursor is not None else "first"
        return f"{_KEY_PREFIX}:{gen}:{limit}:{cursor_part}"

    @staticmethod
    def _make_lock_key(gen, limit, cursor):
        cursor_part = cursor if cursor is not None else "first"
        return f"{_LOCK_PREFIX}:{gen}:{limit}:{cursor_part}"

    def _read_cached(self, key):
        raw = self._client.get(key)
        if raw is None:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        data = json.loads(text)
        if not isinstance(data, dict) or "items" not in data or "nextCursor" not in data:
            return None
        return data

    def _release_lock(self, lock_key, token):
        try:
            self._client.eval(_RELEASE_LOCK_SCRIPT, 1, lock_key, token)
        except _redis_errors():
            logger.warning("Failed to release Redis cache lock", exc_info=False)

    def get_or_build(self, *, limit, cursor, loader):
        if not self.enabled:
            return loader()

        errors = _redis_errors()
        try:
            gen = self._generation()
            cache_key = self.make_cache_key(gen, limit, cursor)
            cached = self._read_cached(cache_key)
            if cached is not None:
                return cached
        except (*errors, ValueError, TypeError):
            logger.warning("Redis unavailable on M2 cache read; falling back to DB")
            return loader()

        lock_key = self._make_lock_key(gen, limit, cursor)
        token = uuid4().hex
        try:
            acquired = bool(self._client.set(lock_key, token, nx=True, px=self._lock_ttl_ms))
        except errors:
            logger.warning("Redis unavailable on M2 cache lock; falling back to DB")
            return loader()

        if acquired:
            try:
                try:
                    cached = self._read_cached(cache_key)
                    if cached is not None:
                        return cached
                except (*errors, ValueError, TypeError):
                    logger.warning("Redis unavailable on M2 cache recheck; falling back to DB")
                result = loader()
                try:
                    self._client.set(cache_key, json.dumps(result), ex=self._ttl_seconds)
                except errors:
                    logger.warning("Redis unavailable on M2 cache write; serving DB result")
                return result
            finally:
                self._release_lock(lock_key, token)

        deadline = time.monotonic() + self._wait_timeout_s
        while time.monotonic() < deadline:
            time.sleep(self._poll_interval_s)
            try:
                cached = self._read_cached(cache_key)
                if cached is not None:
                    return cached
            except (*errors, ValueError, TypeError):
                logger.warning("Redis unavailable while waiting on M2 cache; falling back to DB")
                return loader()

        return loader()

    def invalidate(self):
        if not self.enabled:
            return
        try:
            self._client.incr(GENERATION_KEY)
        except _redis_errors():
            logger.warning("Redis unavailable on M2 cache invalidation")


_cache_lock = threading.Lock()
_cached_instance = None
_cached_config = None


def _build_redis_client(host, port):
    import redis

    return redis.Redis(
        host=host,
        port=port,
        socket_connect_timeout=0.1,
        socket_timeout=0.1,
        decode_responses=True,
    )


def get_open_loads_cache():
    """Return a lazily initialized OpenLoadsCache bound to current Django settings."""
    global _cached_instance, _cached_config
    from django.conf import settings

    enabled = bool(getattr(settings, "MATCHING_CACHE_ENABLED", False))
    host = getattr(settings, "MATCHING_REDIS_HOST", "redis")
    port = int(getattr(settings, "MATCHING_REDIS_PORT", 6379))
    ttl = int(getattr(settings, "MATCHING_CACHE_TTL_SECONDS", 5))
    config_key = (enabled, host, port, ttl)

    if _cached_instance is not None and _cached_config == config_key:
        return _cached_instance

    with _cache_lock:
        if _cached_instance is not None and _cached_config == config_key:
            return _cached_instance
        client = _build_redis_client(host, port) if enabled else None
        _cached_instance = OpenLoadsCache(client=client, enabled=enabled, ttl_seconds=ttl)
        _cached_config = config_key
        return _cached_instance


def reset_open_loads_cache():
    """Clear the cached client instance (used by tests)."""
    global _cached_instance, _cached_config
    with _cache_lock:
        _cached_instance = None
        _cached_config = None


def invalidate_open_loads_cache():
    """Invalidate cached M2 public open-loads pages after load state changes commit."""
    get_open_loads_cache().invalidate()
