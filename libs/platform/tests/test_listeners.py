"""Focused tests for T26 Phase 3 listener separation and JWT audience enforcement."""

import asyncio
import json
import threading
import time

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

    def test_internal_listener_rejects_non_service_role_without_allowlist(self):
        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(internal_spec, FakeTokenVerifier(INTERNAL_AUDIENCE))

        # Valid freight-internal SERVICE token succeeds when no allowlist is set.
        claims = guard.check_request(
            "/internal/v1/escrow/hold",
            _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
        )
        assert claims["roles"] == ["SERVICE"]

        # Mis-issued user token with freight-internal audience is still rejected (403).
        with pytest.raises(PlatformError) as exc:
            guard.check_request(
                "/internal/v1/escrow/hold",
                _bearer("shipper-1", INTERNAL_AUDIENCE, "SHIPPER"),
            )
        assert exc.value.status_code == 403
        assert exc.value.code == "FORBIDDEN"

    def test_public_listener_rejects_service_token_even_with_public_audience(self):
        public_spec, _ = build_listener_specs(_settings())
        guard = ListenerGuard(public_spec, FakeTokenVerifier(PUBLIC_AUDIENCE))

        with pytest.raises(PlatformError) as exc:
            guard.check_request(
                "/api/v1/loads",
                _bearer("matching-service", PUBLIC_AUDIENCE, "SERVICE"),
            )
        assert exc.value.status_code == 403
        assert exc.value.code == "FORBIDDEN"


class TestSignedJwtListenerEnforcement:
    """Genuine RS256 signed-JWT tests (run when PyJWT[crypto] is installed)."""

    def test_signed_jwt_matrix_for_public_and_internal_listeners(self):
        jwt = pytest.importorskip("jwt")
        rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
        platform_jwt = pytest.importorskip("freight_platform.jwt")
        from jwt.algorithms import RSAAlgorithm

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key())) | {
            "kid": "k1",
            "alg": "RS256",
            "use": "sig",
        }
        cache = platform_jwt.JwksCache("unused", fetch=lambda _: {"keys": [public_jwk]})

        def sign(sub: str, aud: str, role: str) -> str:
            now = int(time.time())
            return "Bearer " + jwt.encode(
                {
                    "iss": "freight-auth",
                    "aud": aud,
                    "sub": sub,
                    "roles": [role],
                    "iat": now,
                    "exp": now + 300,
                    "jti": f"{sub}-{aud}-{role}",
                },
                private_key,
                algorithm="RS256",
                headers={"kid": "k1"},
            )

        public_spec, internal_spec = build_listener_specs(_settings())
        pub_guard = ListenerGuard(
            public_spec,
            platform_jwt.TokenVerifier(cache, audience=PUBLIC_AUDIENCE),
        )
        int_guard_default = ListenerGuard(
            internal_spec,
            platform_jwt.TokenVerifier(cache, audience=INTERNAL_AUDIENCE),
        )
        int_guard_allowlist = ListenerGuard(
            internal_spec,
            platform_jwt.TokenVerifier(cache, audience=INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )

        # Public listener.
        assert (
            pub_guard.check_request("/api/v1/loads", sign("u1", PUBLIC_AUDIENCE, "SHIPPER"))["sub"]
            == "u1"
        )
        for bad_header, expected_status in (
            (sign("svc", INTERNAL_AUDIENCE, "SERVICE"), 401),
            (sign("u1", INTERNAL_AUDIENCE, "SHIPPER"), 401),
            (sign("svc", PUBLIC_AUDIENCE, "SERVICE"), 403),
        ):
            with pytest.raises(PlatformError) as exc:
                pub_guard.check_request("/api/v1/loads", bad_header)
            assert exc.value.status_code == expected_status

        # Internal listener (default without allowlist).
        assert int_guard_default.check_request(
            "/internal/v1/escrow/hold",
            sign("matching-service", INTERNAL_AUDIENCE, "SERVICE"),
        )["roles"] == ["SERVICE"]
        for bad_header, expected_status in (
            (sign("u1", PUBLIC_AUDIENCE, "SHIPPER"), 401),
            (sign("u1", INTERNAL_AUDIENCE, "SHIPPER"), 403),
        ):
            with pytest.raises(PlatformError) as exc:
                int_guard_default.check_request("/internal/v1/escrow/hold", bad_header)
            assert exc.value.status_code == expected_status

        # Internal listener (with caller allowlist).
        with pytest.raises(PlatformError) as exc:
            int_guard_allowlist.check_request(
                "/internal/v1/escrow/hold",
                sign("other-service", INTERNAL_AUDIENCE, "SERVICE"),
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

    def test_sync_streaming_response_holds_drain_gate_until_done(self, django_app_for_review):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        def stream():
            yield b"first"
            yield b"second"

        mw = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: StreamingHttpResponse(stream())
        )
        response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))

        # Still counted in-flight after headers are returned.
        assert gate.in_flight == 1
        it = iter(response.streaming_content)
        assert next(it) == b"first"
        assert gate.in_flight == 1

        # wait_for_drain must not return True while stream is open.
        gate.close()
        assert gate.wait_for_drain(timeout=0.03) is False

        # Completing the stream releases the slot exactly once.
        drained = []
        waiter = threading.Thread(target=lambda: drained.append(gate.wait_for_drain(timeout=1.0)))
        waiter.start()
        assert next(it) == b"second"
        with pytest.raises(StopIteration):
            next(it)
        response.close()
        waiter.join(timeout=1.0)

        assert drained == [True]
        assert gate.in_flight == 0

    def test_sync_streaming_early_close_and_error_release_once(self, django_app_for_review):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        # Early close before finishing (and repeated close()).
        def infinite_stream():
            yield b"one"
            yield b"two"

        mw = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: StreamingHttpResponse(infinite_stream())
        )
        response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate.in_flight == 1
        response.close()
        response.close()
        assert gate.in_flight == 0

        # Error raised mid-stream still releases once.
        def broken_stream():
            yield b"ok"
            raise RuntimeError("stream boom")

        mw_err = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: StreamingHttpResponse(broken_stream())
        )
        err_response = mw_err(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate.in_flight == 1
        it = iter(err_response.streaming_content)
        assert next(it) == b"ok"
        with pytest.raises(RuntimeError, match="stream boom"):
            next(it)
        err_response.close()
        assert gate.in_flight == 0

    def test_async_streaming_response_completion_close_and_error(self, django_app_for_review):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        async def run():
            # 1. Normal completion.
            gate = RequestDrainGate()

            async def ok_stream():
                yield b"a"
                yield b"b"

            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(ok_stream())
            )
            resp = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1
            chunks = [chunk async for chunk in resp.streaming_content]
            assert chunks == [b"a", b"b"]
            await resp.aclose()
            resp.close()
            assert gate.in_flight == 0

            # 2. Early aclose / cancellation.
            async def long_stream():
                yield b"first"
                await asyncio.sleep(5)

            mw_long = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(long_stream())
            )
            long_resp = mw_long(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1
            it = aiter(long_resp)
            assert await anext(it) == b"first"
            assert gate.in_flight == 1
            await it.aclose()
            await long_resp.aclose()
            long_resp.close()
            assert gate.in_flight == 0

            # 3. Stream error.
            async def err_stream():
                yield b"ok"
                raise RuntimeError("async boom")

            mw_err = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(err_stream())
            )
            err_resp = mw_err(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1
            err_it = aiter(err_resp.streaming_content)
            assert await anext(err_it) == b"ok"
            with pytest.raises(RuntimeError, match="async boom"):
                await anext(err_it)
            await err_resp.aclose()
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_unstarted_plain_async_stream_aclose_closes_underlying_iterator(
        self, django_app_for_review
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        close_calls = []

        class UnstartedAsyncStream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return b"chunk"

            async def aclose(self):
                close_calls.append(True)

        async def run():
            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(UnstartedAsyncStream())
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            # Close twice without ever iterating.
            await response.aclose()
            await response.aclose()
            response.close()

            assert len(close_calls) == 1
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_sync_stream_close_exception_still_releases_gate_once(
        self, django_app_for_review, monkeypatch: pytest.MonkeyPatch
    ):
        import freight_platform.listeners as listeners_mod
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        # Case 1: Wrapped sync iterator's close() raises during generator close.
        # The original exception must propagate and drain_gate.exit() must run once.
        gate = RequestDrainGate()
        close_calls = []

        class FailingCloseIter:
            def __init__(self, inner):
                self._inner = inner

            def __iter__(self):
                return self

            def __next__(self):
                return next(self._inner)

            def close(self):
                close_calls.append(True)
                raise RuntimeError("sync close boom")

        real_iter = iter
        monkeypatch.setattr(
            listeners_mod,
            "iter",
            lambda obj: FailingCloseIter(real_iter(obj)),
            raising=False,
        )

        mw = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: StreamingHttpResponse([b"chunk"])
        )
        response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate.in_flight == 1

        it = response._iterator
        assert next(it) == b"chunk"
        with pytest.raises(RuntimeError, match="sync close boom"):
            it.close()
        assert close_calls == [True]
        assert gate.in_flight == 0

        # Django's HttpResponseBase.close() suppresses closer exceptions and must not
        # double-decrement the drain gate.
        response.close()
        assert gate.in_flight == 0

        # Case 2: Plain StreamingHttpResponse whose original iterator close() raises
        # when closed via response.close() (Django's _resource_closers contract).
        monkeypatch.undo()
        gate2 = RequestDrainGate()
        orig_close_calls = []

        class FailingCloseStream:
            def __iter__(self):
                yield b"chunk"

            def close(self):
                orig_close_calls.append(True)
                raise RuntimeError("orig sync close boom")

        mw2 = make_listener_middleware(guard, drain_gate=gate2)(
            lambda req: StreamingHttpResponse(FailingCloseStream())
        )
        response2 = mw2(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate2.in_flight == 1
        response2.close()
        assert orig_close_calls == [True]
        assert gate2.in_flight == 0

    def test_async_wrapped_close_exception_still_closes_original_and_releases_once(
        self, django_app_for_review, monkeypatch: pytest.MonkeyPatch
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        original_closed = []

        class OriginalAsyncStream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return b"chunk"

            async def aclose(self):
                original_closed.append(True)

        class FailingWrapperAsyncIter:
            def __init__(self, inner):
                self._inner = inner

            def __aiter__(self):
                return self

            async def __anext__(self):
                return await anext(self._inner)

            async def aclose(self):
                raise RuntimeError("wrapper aclose boom")

        async def run():
            import freight_platform.listeners as listeners_mod

            original = OriginalAsyncStream()
            real_aiter = aiter
            monkeypatch.setattr(
                listeners_mod,
                "aiter",
                lambda obj: FailingWrapperAsyncIter(real_aiter(obj)),
                raising=False,
            )

            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(original)
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            it = response._iterator
            assert await anext(it) == b"chunk"
            with pytest.raises(RuntimeError, match="wrapper aclose boom"):
                await it.aclose()

            assert original_closed == [True]
            assert gate.in_flight == 0

            # Subsequent close calls must be safe and not double-close or double-decrement.
            await response.aclose()
            response.close()
            assert original_closed == [True]
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_plain_async_response_sync_close_without_loop_closes_iterator(
        self, django_app_for_review
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        original_closed = []

        class UnstartedAsyncStream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return b"chunk"

            async def aclose(self):
                original_closed.append(True)

        mw = make_listener_middleware(guard, drain_gate=gate)(
            lambda req: StreamingHttpResponse(UnstartedAsyncStream())
        )
        response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
        assert gate.in_flight == 1

        response.close()
        response.close()
        assert original_closed == [True]
        assert gate.in_flight == 0

    def test_plain_async_response_sync_close_in_running_loop_holds_gate_until_task_finishes(
        self, django_app_for_review
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        original_closed = []

        async def run():
            release_close = asyncio.Event()

            class SlowCloseAsyncStream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return b"chunk"

                async def aclose(self):
                    await release_close.wait()
                    original_closed.append(True)

            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(SlowCloseAsyncStream())
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            # Sync close inside a running loop must schedule async cleanup and keep the
            # drain gate held until the cleanup task completes.
            response.close()
            await asyncio.sleep(0)
            assert gate.in_flight == 1
            assert original_closed == []

            release_close.set()
            await response._platform_drain_close_task
            assert original_closed == [True]
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_async_original_aclose_exception_still_releases_gate_once(self, django_app_for_review):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        original_closed = []

        class FailingOriginalAsyncStream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                return b"chunk"

            async def aclose(self):
                original_closed.append(True)
                raise RuntimeError("original aclose boom")

        async def run():
            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(FailingOriginalAsyncStream())
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            it = aiter(response)
            assert await anext(it) == b"chunk"
            with pytest.raises(RuntimeError, match="original aclose boom"):
                await response.aclose()

            assert original_closed == [True]
            assert gate.in_flight == 0

            await response.aclose()
            response.close()
            assert original_closed == [True]
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_async_cancellation_and_correlation_middleware_stacking(self, django_app_for_review):
        from django.core.handlers.asgi import ASGIHandler
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.correlation import CorrelationMiddleware, get_correlation_id
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()
        seen_ids = []

        async def run():
            sending = asyncio.Event()

            async def stream():
                try:
                    yield b"first"
                    yield b"second"
                finally:
                    seen_ids.append(get_correlation_id())

            correlated = CorrelationMiddleware(lambda req: StreamingHttpResponse(stream()))
            mw = make_listener_middleware(guard, drain_gate=gate)(correlated)
            request = rf.get(
                "/internal/v1/escrow/hold",
                HTTP_AUTHORIZATION=auth,
                HTTP_X_CORRELATION_ID="corr-cancel-1",
            )
            response = mw(request)
            assert gate.in_flight == 1

            async def send(message):
                if message["type"] == "http.response.body":
                    sending.set()
                    await asyncio.Event().wait()

            task = asyncio.create_task(ASGIHandler().send_response(response, send))
            await sending.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            await response.aclose()
            response.close()
            assert seen_ids == ["corr-cancel-1"]
            assert get_correlation_id() is None
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_sync_close_create_task_failure_releases_gate_without_leak(
        self, django_app_for_review, monkeypatch: pytest.MonkeyPatch
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        async def run():
            async def stream():
                yield b"chunk"

            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(stream())
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            loop = asyncio.get_running_loop()

            def fail_create_task(coro):
                coro.close()
                raise RuntimeError("Event loop is closed")

            with monkeypatch.context() as mp:
                mp.setattr(loop, "create_task", fail_create_task)
                response.close()
            assert gate.in_flight == 0

        asyncio.run(run())

    def test_sync_close_scheduled_task_exception_is_retrieved_and_releases_gate(
        self, django_app_for_review, caplog
    ):
        from django.http import StreamingHttpResponse
        from django.test import RequestFactory
        from freight_platform.lifecycle import RequestDrainGate

        _, internal_spec = build_listener_specs(_settings())
        guard = ListenerGuard(
            internal_spec,
            FakeTokenVerifier(INTERNAL_AUDIENCE),
            allowed_callers={"matching-service"},
        )
        gate = RequestDrainGate()
        auth = _bearer("matching-service", INTERNAL_AUDIENCE, "SERVICE")
        rf = RequestFactory()

        async def run():
            class FailingStream:
                def __aiter__(self):
                    return self

                async def __anext__(self):
                    return b"chunk"

                async def aclose(self):
                    raise RuntimeError("scheduled cleanup boom")

            mw = make_listener_middleware(guard, drain_gate=gate)(
                lambda req: StreamingHttpResponse(FailingStream())
            )
            response = mw(rf.get("/internal/v1/escrow/hold", HTTP_AUTHORIZATION=auth))
            assert gate.in_flight == 1

            with caplog.at_level("WARNING", logger="freight_platform.listeners"):
                response.close()
                task = response._platform_drain_close_task
                with pytest.raises(RuntimeError, match="scheduled cleanup boom"):
                    await task
                # Allow done callback to execute.
                await asyncio.sleep(0)

            assert gate.in_flight == 0
            assert "Async streaming cleanup failed" in caplog.text

        asyncio.run(run())
