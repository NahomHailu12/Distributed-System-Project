"""Focused tests for T26 Phase 3 listener separation and JWT audience enforcement."""

import json

import pytest

from freight_platform.config import PlatformSettings
from freight_platform.consul import build_service_registrations
from freight_platform.errors import PlatformError
from freight_platform.listeners import (
    INTERNAL_AUDIENCE,
    PUBLIC_AUDIENCE,
    ListenerGuard,
    build_listener_specs,
    extract_bearer_token,
    make_listener_middleware,
)


def _settings(**overrides: str) -> PlatformSettings:
    env = {
        "INFRA_CONSUL_URL": "http://consul:8500",
        "INFRA_RABBITMQ_HOST": "rabbitmq",
        "INFRA_REDIS_HOST": "redis",
    }
    env.update(overrides)
    return PlatformSettings.load(env)


class FakeTokenVerifier:
    """Minimal audience-checking verifier matching TokenVerifier's contract."""

    def __init__(self, audience: str) -> None:
        self.audience = audience

    def verify(self, token: str) -> dict:
        try:
            payload = json.loads(token)
        except json.JSONDecodeError:
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401) from None
        if not isinstance(payload, dict) or payload.get("aud") != self.audience:
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        if not payload.get("sub") or not isinstance(payload.get("roles"), list):
            raise PlatformError("INVALID_TOKEN", "Invalid access token", 401)
        return payload


def _bearer(sub: str, aud: str, role: str) -> str:
    compact = json.dumps({"sub": sub, "aud": aud, "roles": [role]}, separators=(",", ":"))
    return f"Bearer {compact}"


class TestListenerSpecsAndAlignment:
    def test_specs_match_phase2_consul_ports(self):
        settings = _settings()
        public_spec, internal_spec = build_listener_specs(settings)
        public_reg, internal_reg = build_service_registrations(
            settings,
            service_name="matching",
            instance="1",
            address="10.0.0.5",
        )

        assert public_spec.name == "public"
        assert public_spec.port == 8000 == public_reg["Port"]
        assert public_spec.audience == PUBLIC_AUDIENCE == "freight-api"
        assert public_spec.route_prefix == "/api/v1/"

        assert internal_spec.name == "internal"
        assert internal_spec.port == 9000 == internal_reg["Port"]
        assert internal_spec.audience == INTERNAL_AUDIENCE == "freight-internal"
        assert internal_spec.route_prefix == "/internal/v1/"

    def test_identical_or_invalid_ports_rejected(self):
        settings = _settings()
        with pytest.raises(ValueError, match="must differ"):
            build_listener_specs(settings, public_port=8000, internal_port=8000)
        with pytest.raises(ValueError, match="public_port"):
            build_listener_specs(settings, public_port=0, internal_port=9000)
        with pytest.raises(ValueError, match="internal_port"):
            build_listener_specs(
                settings,
                public_port=8000,
                internal_port=True,  # type: ignore[arg-type]
            )

    def test_mismatched_verifier_audience_fails_fast(self):
        public_spec, internal_spec = build_listener_specs(_settings())
        with pytest.raises(ValueError, match="does not match"):
            ListenerGuard(public_spec, FakeTokenVerifier(INTERNAL_AUDIENCE))
        with pytest.raises(ValueError, match="does not match"):
            ListenerGuard(internal_spec, FakeTokenVerifier(PUBLIC_AUDIENCE))


class TestListenerRouteSeparation:
    def test_public_listener_serves_api_and_blocks_internal(self):
        public_spec, _ = build_listener_specs(_settings())
        guard = ListenerGuard(public_spec, FakeTokenVerifier(PUBLIC_AUDIENCE))

        claims = guard.check_request(
            "/api/v1/loads",
            _bearer("shipper-1", PUBLIC_AUDIENCE, "SHIPPER"),
        )
        assert claims == {"sub": "shipper-1", "aud": "freight-api", "roles": ["SHIPPER"]}

        for blocked in (
            "/internal",
            "/internal/v1/escrow/hold",
            "/internal/secret",
            "/api/v1/../internal/v1/escrow/hold",
            "//internal/v1/escrow/hold",
            "/_lab/api/v1/loads",
            "/unknown",
        ):
            with pytest.raises(PlatformError) as exc:
                guard.check_request(blocked, _bearer("svc", INTERNAL_AUDIENCE, "SERVICE"))
            assert exc.value.status_code == 404

    def test_internal_listener_serves_internal_and_blocks_public(self):
        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )

        claims = guard.check_request(
            "/internal/v1/escrow/hold",
            _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
        )
        assert claims == {
            "sub": "matching-service",
            "aud": "freight-internal",
            "roles": ["SERVICE"],
        }

        for blocked in ("/api/v1/loads", "/_lab/api/v1/loads", "/internal/other", "/unknown"):
            with pytest.raises(PlatformError) as exc:
                guard.check_request(
                    blocked,
                    _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
                )
            assert exc.value.status_code == 404

    def test_probes_allowed_unauthenticated_on_both_listeners(self):
        public_spec, internal_spec = build_listener_specs(_settings())
        pub_guard = ListenerGuard(public_spec, FakeTokenVerifier(PUBLIC_AUDIENCE))
        int_guard = ListenerGuard(internal_spec, FakeTokenVerifier(INTERNAL_AUDIENCE))

        for path in ("/health", "/ready"):
            assert pub_guard.check_request(path, None) is None
            assert int_guard.check_request(path, None) is None


class TestAudienceAndCallerAuthorization:
    def test_wrong_audience_returns_401_on_both_listeners(self):
        public_spec, internal_spec = build_listener_specs(_settings())
        pub_guard = ListenerGuard(public_spec, FakeTokenVerifier(PUBLIC_AUDIENCE))
        int_guard = ListenerGuard(internal_spec, FakeTokenVerifier(INTERNAL_AUDIENCE))

        # Service token on public listener (8000) -> 401.
        with pytest.raises(PlatformError) as exc:
            pub_guard.check_request(
                "/api/v1/loads",
                _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
            )
        assert exc.value.status_code == 401

        # User token on internal listener (9000) -> 401.
        with pytest.raises(PlatformError) as exc:
            int_guard.check_request(
                "/internal/v1/escrow/hold",
                _bearer("shipper-1", PUBLIC_AUDIENCE, "SHIPPER"),
            )
        assert exc.value.status_code == 401

    @pytest.mark.parametrize(
        "header",
        [None, "", "Basic abc", "Bearer", "Bearer one two"],
    )
    def test_missing_or_malformed_bearer_header_returns_401(self, header):
        with pytest.raises(PlatformError) as exc:
            extract_bearer_token(header)
        assert exc.value.status_code == 401

    def test_unauthorized_caller_with_valid_service_token_returns_403(self):
        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )

        # Valid freight-internal SERVICE token, but caller is not allowed -> 403.
        with pytest.raises(PlatformError) as exc:
            guard.check_request(
                "/internal/v1/escrow/hold",
                _bearer("shipment-service", INTERNAL_AUDIENCE, "SERVICE"),
            )
        assert exc.value.status_code == 403
        assert exc.value.code == "FORBIDDEN"

        # Valid freight-internal token, but non-SERVICE role -> 403.
        with pytest.raises(PlatformError) as exc:
            guard.check_request(
                "/internal/v1/escrow/hold",
                _bearer("matching-service", INTERNAL_AUDIENCE, "ADMIN"),
            )
        assert exc.value.status_code == 403


class TestLabOnlyBehavior:
    def test_lab_routes_rejected_outside_lab_env(self):
        public_spec, internal_spec = build_listener_specs(_settings())
        with pytest.raises(ValueError, match="only on the public listener in lab env"):
            ListenerGuard(
                public_spec,
                FakeTokenVerifier(PUBLIC_AUDIENCE),
                freight_env="production",
                lab_enabled=True,
            )
        with pytest.raises(ValueError, match="only on the public listener in lab env"):
            ListenerGuard(
                internal_spec,
                FakeTokenVerifier(INTERNAL_AUDIENCE),
                freight_env="lab",
                lab_enabled=True,
            )

    def test_lab_routes_in_lab_env_still_require_public_audience(self):
        public_spec, _ = build_listener_specs(_settings(FREIGHT_ENV="lab"))
        guard = ListenerGuard(
            public_spec,
            FakeTokenVerifier(PUBLIC_AUDIENCE),
            freight_env="lab",
            lab_enabled=True,
        )

        with pytest.raises(PlatformError) as exc:
            guard.check_request("/_lab/api/v1/loads", None)
        assert exc.value.status_code == 401

        claims = guard.check_request(
            "/_lab/api/v1/loads",
            _bearer("shipper-1", PUBLIC_AUDIENCE, "SHIPPER"),
        )
        assert claims["sub"] == "shipper-1"


class TestDjangoMiddlewareAdapter:
    def test_middleware_enforces_404_401_403_and_passes_claims(self, django_app_for_review):
        from django.http import JsonResponse
        from django.test import RequestFactory

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        mw = make_listener_middleware(guard)(
            lambda req: JsonResponse({"sub": req.token_claims["sub"]})
        )
        rf = RequestFactory()

        r404 = mw(rf.get("/api/v1/loads"))
        assert r404.status_code == 404

        r401 = mw(
            rf.get(
                "/internal/v1/escrow/hold",
                HTTP_AUTHORIZATION=_bearer("user", PUBLIC_AUDIENCE, "SHIPPER"),
            )
        )
        assert r401.status_code == 401

        r403 = mw(
            rf.get(
                "/internal/v1/escrow/hold",
                HTTP_AUTHORIZATION=_bearer("other-svc", INTERNAL_AUDIENCE, "SERVICE"),
            )
        )
        assert r403.status_code == 403

        r200 = mw(
            rf.get(
                "/internal/v1/escrow/hold",
                HTTP_AUTHORIZATION=_bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
            )
        )
        assert r200.status_code == 200
        assert json.loads(r200.content) == {"sub": "matching-service"}

    def test_middleware_drain_gate_normal_exception_and_shutdown(self, django_app_for_review):
        from django.http import JsonResponse
        from django.test import RequestFactory

        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        rf = RequestFactory()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")

        def ok_view(req):
            assert gate.in_flight == 1
            return JsonResponse({"ok": True})

        def failing_view(req):
            assert gate.in_flight == 1
            raise RuntimeError("boom")

        ok_mw = make_listener_middleware(guard, drain_gate=gate)(ok_view)
        fail_mw = make_listener_middleware(guard, drain_gate=gate)(failing_view)

        assert ok_mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth)).status_code == 200
        assert gate.in_flight == 0

        with pytest.raises(RuntimeError, match="boom"):
            fail_mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate.in_flight == 0

        gate.close()
        r503 = ok_mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert r503.status_code == 503
        assert json.loads(r503.content)["error"] == "SERVICE_UNAVAILABLE"
        assert gate.in_flight == 0

        # Probes remain reachable even when the drain gate is closed.
        probe_mw = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: JsonResponse({"status": "ok"})
        )
        assert probe_mw(rf.get("/health")).status_code == 200
        assert probe_mw(rf.get("/ready")).status_code == 200
