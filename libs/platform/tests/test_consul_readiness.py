"""Focused unit tests for T26 Phase 2 readiness metadata and Consul registration."""

import copy
import json
import threading
import time
from datetime import timedelta
from io import BytesIO
from unittest.mock import MagicMock

import pytest

from freight_platform.config import PlatformSettings
from freight_platform.consul import (
    ConsulClient,
    ConsulRegistrar,
    build_service_registrations,
    format_consul_duration,
)
from freight_platform.health import ShutdownState, health, health_urlpatterns, make_ready_view


def _settings(**overrides: str) -> PlatformSettings:
    env = {
        "INFRA_CONSUL_URL": "http://consul:8500",
        "INFRA_RABBITMQ_HOST": "rabbitmq",
        "INFRA_REDIS_HOST": "redis",
    }
    env.update(overrides)
    return PlatformSettings.load(env)


class FakeConsulAgent:
    """In-memory fake Consul agent supporting transient failures."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.services: dict[str, dict] = {}
        self.register_calls: list[str] = []
        self.deregister_calls: list[str] = []
        self.fail_list = False
        self.fail_register_ids: set[str] = set()
        self.fail_deregister_ids: set[str] = set()
        self.registered_event = threading.Event()

    def list_services(self) -> dict[str, dict]:
        with self.lock:
            if self.fail_list:
                raise OSError("consul unavailable")
            # Mirror Consul's /v1/agent/services shape ("Service" instead of "Name").
            return {
                service_id: {
                    "ID": payload["ID"],
                    "Service": payload.get("Service", payload.get("Name")),
                    "Address": payload["Address"],
                    "Port": payload["Port"],
                    "Tags": list(payload.get("Tags", [])),
                }
                for service_id, payload in self.services.items()
            }

    def register(self, payload: dict) -> None:
        with self.lock:
            service_id = payload["ID"]
            self.register_calls.append(service_id)
            if service_id in self.fail_register_ids:
                raise OSError(f"register failed for {service_id}")
            self.services[service_id] = copy.deepcopy(payload)
            if len(self.services) >= 2:
                self.registered_event.set()

    def deregister(self, service_id: str) -> None:
        with self.lock:
            self.deregister_calls.append(service_id)
            if service_id in self.fail_deregister_ids:
                raise OSError(f"deregister failed for {service_id}")
            self.services.pop(service_id, None)


class TestReadinessMetadata:
    def test_ready_preserves_minimal_body_without_metadata(self, django_app_for_review):
        from django.test import RequestFactory

        view = make_ready_view(ShutdownState(), lambda: True)
        response = view(RequestFactory().get("/ready"))
        assert response.status_code == 200
        assert json.loads(response.content) == {"status": "ready"}

    def test_ready_returns_versions_and_instance_when_configured(self, django_app_for_review):
        from django.test import RequestFactory

        view = make_ready_view(
            ShutdownState(),
            lambda: True,
            version="0.2.0",
            config_version="abc1234",
            instance="matching-1",
        )
        response = view(RequestFactory().get("/ready"))
        assert response.status_code == 200
        assert json.loads(response.content) == {
            "status": "ready",
            "VERSION": "0.2.0",
            "CONFIG_VERSION": "abc1234",
            "instance": "matching-1",
        }

    def test_ready_returns_503_with_metadata_when_db_down(self, django_app_for_review):
        from django.test import RequestFactory

        def broken_db():
            raise RuntimeError("secret-db-password")

        view = make_ready_view(
            ShutdownState(),
            broken_db,
            version="0.2.0",
            config_version="abc1234",
            instance="matching-1",
        )
        request = RequestFactory().get("/ready")
        response = view(request)
        assert response.status_code == 503
        assert json.loads(response.content) == {
            "status": "not_ready",
            "VERSION": "0.2.0",
            "CONFIG_VERSION": "abc1234",
            "instance": "matching-1",
        }
        assert b"secret-db-password" not in response.content
        assert health(RequestFactory().get("/health")).status_code == 200

    def test_ready_returns_503_when_shutting_down(self, django_app_for_review):
        from django.test import RequestFactory

        state = ShutdownState()
        state.begin_shutdown()
        view = make_ready_view(
            state,
            lambda: True,
            version="0.2.0",
            config_version="abc1234",
            instance="matching-1",
        )
        response = view(RequestFactory().get("/ready"))
        assert response.status_code == 503
        assert json.loads(response.content)["status"] == "not_ready"
        assert json.loads(response.content)["VERSION"] == "0.2.0"

    def test_health_urlpatterns_passes_metadata(self, django_app_for_review):
        from django.test import RequestFactory

        patterns = health_urlpatterns(
            ShutdownState(),
            lambda: True,
            version="1.2.3",
            config_version="def5678",
            instance="escrow-2",
        )
        ready_pattern = next(p for p in patterns if p.name == "ready")
        response = ready_pattern.callback(RequestFactory().get("/ready"))
        assert response.status_code == 200
        assert json.loads(response.content) == {
            "status": "ready",
            "VERSION": "1.2.3",
            "CONFIG_VERSION": "def5678",
            "instance": "escrow-2",
        }


class TestConsulPayloads:
    @pytest.mark.parametrize(
        ("duration", "expected"),
        [
            (timedelta(milliseconds=500), "500ms"),
            (timedelta(milliseconds=1500), "1500ms"),
            (timedelta(seconds=2), "2s"),
            (timedelta(seconds=30), "30s"),
            (timedelta(minutes=2), "2m"),
            (timedelta(hours=1), "1h"),
            (timedelta(days=2), "48h"),
            (timedelta(days=1, milliseconds=500), "86400500ms"),
            (timedelta(seconds=1, microseconds=999), "1s"),
        ],
    )
    def test_format_consul_duration(self, duration: timedelta, expected: str):
        assert format_consul_duration(duration) == expected

    @pytest.mark.parametrize(
        "bad",
        [timedelta(0), timedelta(seconds=-1), timedelta(microseconds=500)],
    )
    def test_format_consul_duration_rejects_non_positive(self, bad: timedelta):
        with pytest.raises(ValueError, match="positive"):
            format_consul_duration(bad)

    def test_public_and_internal_registrations_from_settings(self):
        settings = _settings(
            POLICY_CHECK_INTERVAL="2s",
            POLICY_CHECK_TIMEOUT="500ms",
            POLICY_DEREGISTER_AFTER="30s",
        )
        public, internal = build_service_registrations(
            settings,
            service_name="matching",
            instance="inst-1",
            address="10.0.0.5",
            public_tags=[
                "traefik.enable=true",
                "traefik.http.routers.matching.rule=PathPrefix(`/api/v1/loads`)",
            ],
        )

        assert public["ID"] == "matching-inst-1"
        assert public["Name"] == "matching"
        assert public["Address"] == "10.0.0.5"
        assert public["Port"] == 8000
        assert public["Tags"] == [
            "traefik.enable=true",
            "traefik.http.services.matching.loadbalancer.server.port=8000",
            "traefik.http.routers.matching.rule=PathPrefix(`/api/v1/loads`)",
        ]
        assert public["Check"] == {
            "HTTP": "http://10.0.0.5:8000/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        }

        assert internal["ID"] == "matching-internal-inst-1"
        assert internal["Name"] == "matching-internal"
        assert internal["Address"] == "10.0.0.5"
        assert internal["Port"] == 9000
        assert internal["Tags"] == []
        assert internal["Check"] == {
            "HTTP": "http://10.0.0.5:9000/ready",
            "Interval": "2s",
            "Timeout": "500ms",
            "DeregisterCriticalServiceAfter": "30s",
        }

    def test_invalid_registration_arguments_rejected(self):
        settings = _settings()
        with pytest.raises(ValueError, match="service_name"):
            build_service_registrations(
                settings, service_name="Matching", instance="i1", address="10.0.0.1"
            )
        with pytest.raises(ValueError, match="instance"):
            build_service_registrations(
                settings, service_name="matching", instance=" i1 ", address="10.0.0.1"
            )
        with pytest.raises(ValueError, match="address"):
            build_service_registrations(
                settings, service_name="matching", instance="i1", address=""
            )
        with pytest.raises(ValueError, match="must differ"):
            build_service_registrations(
                settings,
                service_name="matching",
                instance="i1",
                address="10.0.0.1",
                public_port=8000,
                internal_port=8000,
            )
        with pytest.raises(ValueError, match="public_port"):
            build_service_registrations(
                settings,
                service_name="matching",
                instance="i1",
                address="10.0.0.1",
                public_port=True,  # type: ignore[arg-type]
            )


class TestConsulRegistrar:
    def test_reconcile_skips_already_registered_services(self):
        agent = FakeConsulAgent()
        services = build_service_registrations(
            _settings(), service_name="stub", instance="1", address="10.0.0.2"
        )
        registrar = ConsulRegistrar(agent, services)

        assert registrar.reconcile_once() is True
        assert agent.register_calls == ["stub-1", "stub-internal-1"]

        # Second reconcile must not re-register passing checks.
        assert registrar.reconcile_once() is True
        assert agent.register_calls == ["stub-1", "stub-internal-1"]

    @pytest.mark.parametrize(
        ("field", "stale_value"),
        [
            ("Service", "old-stub"),
            ("Address", "10.0.0.99"),
            ("Port", 8999),
            ("Tags", ["stale.tag=true"]),
        ],
    )
    def test_reconcile_reregisters_on_drift(self, field: str, stale_value):
        agent = FakeConsulAgent()
        services = build_service_registrations(
            _settings(), service_name="stub", instance="drift", address="10.0.0.2"
        )
        registrar = ConsulRegistrar(agent, services)
        assert registrar.reconcile_once() is True
        assert agent.register_calls == ["stub-drift", "stub-internal-drift"]

        # Mutate the stored Consul registration to simulate drift.
        key = "Name" if field == "Service" else field
        agent.services["stub-drift"][key] = stale_value

        assert registrar.reconcile_once() is True
        assert agent.register_calls == ["stub-drift", "stub-internal-drift", "stub-drift"]
        assert agent.services["stub-drift"]["Address"] == "10.0.0.2"
        assert agent.services["stub-drift"]["Port"] == 8000
        assert agent.services["stub-drift"]["Name"] == "stub"
        assert agent.services["stub-drift"]["Tags"] == services[0]["Tags"]

    def test_partial_registration_failure_continues_and_recovers(self):
        agent = FakeConsulAgent()
        agent.fail_register_ids.add("stub-partial")
        services = build_service_registrations(
            _settings(), service_name="stub", instance="partial", address="10.0.0.6"
        )
        registrar = ConsulRegistrar(agent, services)

        # First pass: public fails, internal still registers.
        assert registrar.reconcile_once() is False
        assert "stub-partial" not in agent.services
        assert "stub-internal-partial" in agent.services

        # Second pass: public recovers, internal is not re-registered.
        agent.fail_register_ids.clear()
        agent.register_calls.clear()
        assert registrar.reconcile_once() is True
        assert agent.register_calls == ["stub-partial"]
        assert set(agent.services) == {"stub-partial", "stub-internal-partial"}

    def test_stop_prevents_registration_after_list_services(self):
        agent = FakeConsulAgent()
        services = build_service_registrations(
            _settings(), service_name="stub", instance="race", address="10.0.0.7"
        )
        registrar = ConsulRegistrar(agent, services)

        def list_then_stop():
            registrar._stop.set()
            return {}

        agent.list_services = list_then_stop  # type: ignore[method-assign]
        assert registrar.reconcile_once() is False
        assert agent.register_calls == []

    def test_stop_logs_warning_when_thread_does_not_exit(self, caplog):
        entered = threading.Event()
        release = threading.Event()
        agent = FakeConsulAgent()

        def blocking_list():
            entered.set()
            release.wait(timeout=2.0)
            return {}

        agent.list_services = blocking_list  # type: ignore[method-assign]
        services = build_service_registrations(
            _settings(), service_name="stub", instance="slow", address="10.0.0.8"
        )
        registrar = ConsulRegistrar(agent, services, reconcile_interval=0.5, retry_delay=0.5)
        registrar.start()
        assert entered.wait(timeout=1.0)

        with caplog.at_level("WARNING", logger="freight_platform.consul"):
            results = registrar.stop(deregister=True, join_timeout=0.05)

        assert registrar.is_running is True
        assert "still alive" in caplog.text
        assert "shutdown is incomplete" in caplog.text
        assert results == {"stub-slow": True, "stub-internal-slow": True}

        # Clean up background thread and verify no late registrations happened.
        release.set()
        registrar._thread.join(timeout=1.0)  # type: ignore[union-attr]
        assert registrar.is_running is False
        assert agent.register_calls == []

    def test_background_retry_and_recovery_without_blocking_start(self):
        agent = FakeConsulAgent()
        agent.fail_list = True
        services = build_service_registrations(
            _settings(), service_name="stub", instance="2", address="10.0.0.3"
        )
        registrar = ConsulRegistrar(agent, services, reconcile_interval=0.05, retry_delay=0.02)

        start = time.monotonic()
        registrar.start()
        registrar.start()  # idempotent
        assert time.monotonic() - start < 0.5
        assert not agent.services

        # Consul comes back online.
        with agent.lock:
            agent.fail_list = False
        assert agent.registered_event.wait(timeout=2.0)
        assert set(agent.services) == {"stub-2", "stub-internal-2"}

        results = registrar.stop(deregister=True)
        assert results == {"stub-2": True, "stub-internal-2": True}
        assert agent.services == {}

    def test_deregister_all_isolates_failures(self):
        agent = FakeConsulAgent()
        agent.fail_deregister_ids.add("stub-3")
        services = build_service_registrations(
            _settings(), service_name="stub", instance="3", address="10.0.0.4"
        )
        registrar = ConsulRegistrar(agent, services)
        registrar.reconcile_once()

        results = registrar.stop(deregister=True)
        assert results == {"stub-3": False, "stub-internal-3": True}
        assert set(agent.deregister_calls) == {"stub-3", "stub-internal-3"}
        assert "stub-internal-3" not in agent.services

    def test_stop_without_deregister(self):
        agent = FakeConsulAgent()
        services = build_service_registrations(
            _settings(), service_name="stub", instance="4", address="10.0.0.5"
        )
        registrar = ConsulRegistrar(agent, services, reconcile_interval=0.5, retry_delay=0.5)
        registrar.reconcile_once()
        results = registrar.stop(deregister=False)
        assert results == {}
        assert agent.deregister_calls == []

    def test_invalid_intervals_rejected(self):
        agent = FakeConsulAgent()
        with pytest.raises(ValueError, match="positive"):
            ConsulRegistrar(agent, [], reconcile_interval=0)
        with pytest.raises(ValueError, match="positive"):
            ConsulRegistrar(agent, [], retry_delay=-1)


class TestConsulClient:
    def test_http_requests_contract(self, monkeypatch: pytest.MonkeyPatch):
        calls = []

        def fake_urlopen(request, timeout):
            calls.append((request.get_method(), request.full_url, request.data, timeout))
            response = MagicMock()
            response.__enter__.return_value = BytesIO(b'{"stub-1": {}}')
            return response

        monkeypatch.setattr("freight_platform.consul.urlopen", fake_urlopen)
        client = ConsulClient("http://consul:8500/", timeout=1.5)

        assert client.list_services() == {"stub-1": {}}
        client.register({"ID": "stub-1", "Name": "stub"})
        client.deregister("stub/1")

        assert calls[0][:2] == ("GET", "http://consul:8500/v1/agent/services")
        assert calls[0][3] == 1.5
        assert calls[1][:2] == ("PUT", "http://consul:8500/v1/agent/service/register")
        assert json.loads(calls[1][2]) == {"ID": "stub-1", "Name": "stub"}
        assert calls[2][:2] == ("PUT", "http://consul:8500/v1/agent/service/deregister/stub%2F1")
