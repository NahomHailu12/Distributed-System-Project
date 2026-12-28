"""Bounded Prometheus instruments for LLD 8.7 and 8.12."""

from contextlib import contextmanager
from time import monotonic

from prometheus_client import REGISTRY, Counter, Gauge, Histogram

from freight_platform.consumer import QUEUE_BINDINGS

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


class PlatformMetrics:
    """Create once per process. Configure finite labels from deployment configuration."""

    def __init__(
        self, service, *, routes=(), callers=(), targets=(), instances=(), registry=REGISTRY
    ):
        self.service = service
        self.routes = frozenset(routes)
        self.callers = frozenset(callers)
        self.targets = frozenset(targets)
        self.instances = frozenset(instances)
        self.http_requests = Counter(
            "http_requests_total",
            "HTTP requests",
            ["service", "route", "method", "status", "caller"],
            registry=registry,
        )
        self.http_latency = Histogram(
            "http_request_duration_seconds",
            "HTTP request duration",
            ["service", "route", "method", "status", "caller"],
            registry=registry,
        )
        self.upstream_requests = Counter(
            "upstream_requests_total", "Upstream requests", ["target", "status"], registry=registry
        )
        self.upstream_latency = Histogram(
            "upstream_latency_seconds", "Upstream request duration", ["target"], registry=registry
        )
        self.upstream_retries = Counter(
            "upstream_retries_total", "Upstream retries", registry=registry
        )
        self.breaker_state = Gauge(
            "breaker_state", "Closed=0, half-open=1, open=2", ["target"], registry=registry
        )
        self.replica_health = Gauge(
            "replica_health", "Replica health (0 or 1)", ["target", "instance"], registry=registry
        )
        self.event_latency = Histogram(
            "event_processing_seconds",
            "Event processing duration",
            ["queue", "outcome"],
            registry=registry,
        )
        self.consumer_retries = Counter(
            "consumer_retries_total", "Consumer retry transfers", ["queue"], registry=registry
        )
        self.queue_depth = Gauge(
            "consumer_queue_depth", "Observed queue depth", ["queue", "kind"], registry=registry
        )
        self.edge_requests = Counter(
            "edge_auth_requests_total",
            "Edge authentication requests",
            ["result"],
            registry=registry,
        )
        self.edge_latency = Histogram(
            "edge_auth_latency_seconds", "Edge authentication duration", registry=registry
        )
        self.jwks_age = Gauge(
            "jwks_age_seconds", "Age of last successful JWKS fetch", registry=registry
        )

    def record_http(self, route, method, status, caller, seconds):
        labels = (
            self.service,
            route if route in self.routes else "other",
            method if method in _METHODS else "OTHER",
            str(status) if type(status) is int and 100 <= status <= 599 else "other",
            caller if caller in self.callers else "other",
        )
        self.http_requests.labels(*labels).inc()
        self.http_latency.labels(*labels).observe(seconds)

    def record_upstream(self, target, status, seconds, *, retries=0):
        if target not in self.targets:
            raise ValueError("Unknown upstream target")
        if not (
            (type(status) is int and 100 <= status <= 599)
            or (isinstance(status, str) and status in {"connect_error", "timeout"})
        ):
            raise ValueError("Invalid HTTP status")
        if type(retries) is not int or retries < 0:
            raise ValueError("Invalid retry count")
        self.upstream_requests.labels(target, str(status)).inc()
        self.upstream_latency.labels(target).observe(seconds)
        self.upstream_retries.inc(retries)

    def set_breaker(self, target, state):
        if target not in self.targets or state not in (0, 1, 2):
            raise ValueError("Invalid breaker state or target")
        self.breaker_state.labels(target).set(state)

    def set_replica(self, target, instance, healthy):
        if target not in self.targets or instance not in self.instances:
            raise ValueError("Unknown replica")
        self.replica_health.labels(target, instance).set(int(bool(healthy)))

    @contextmanager
    def time_event(self, queue):
        if queue not in QUEUE_BINDINGS:
            raise ValueError("Unknown queue")
        start, outcome = monotonic(), "success"
        try:
            yield
        except Exception:
            outcome = "failed"
            raise
        finally:
            self.event_latency.labels(queue, outcome).observe(monotonic() - start)

    def record_retry(self, queue):
        if queue not in QUEUE_BINDINGS:
            raise ValueError("Unknown queue")
        self.consumer_retries.labels(queue).inc()

    def set_queue_depth(self, queue, kind, depth):
        if queue not in QUEUE_BINDINGS or kind not in ("main", "retry", "dlq") or depth < 0:
            raise ValueError("Invalid queue depth")
        self.queue_depth.labels(queue, kind).set(depth)

    def record_edge(self, result, seconds):
        if result not in ("success", "denied", "unavailable"):
            raise ValueError("Invalid authentication result")
        self.edge_requests.labels(result).inc()
        self.edge_latency.observe(seconds)

    def bind_jwks_cache(self, cache):
        """Report cache age at scrape time without adding request-specific labels."""

        def age():
            seconds = cache.age_seconds()
            return float("nan") if seconds is None else seconds

        self.jwks_age.set_function(age)


class MetricsMiddleware:
    """Record resolved URL patterns only. Set FREIGHT_PLATFORM_METRICS in settings."""

    def __init__(self, get_response):
        from django.conf import settings

        self.get_response = get_response
        self.metrics = settings.FREIGHT_PLATFORM_METRICS

    def __call__(self, request):
        start, status = monotonic(), 500
        try:
            response = self.get_response(request)
            status = response.status_code
            return response
        finally:
            match = getattr(request, "resolver_match", None)
            self.metrics.record_http(
                getattr(match, "route", None),
                request.method,
                status,
                getattr(request, "caller", None),
                monotonic() - start,
            )
