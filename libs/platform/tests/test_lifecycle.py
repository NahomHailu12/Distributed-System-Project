"""Focused tests for T26 Phase 4 SIGTERM lifecycle, shared readiness, and draining."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from freight_platform.config import PlatformSettings
from freight_platform.consul import ConsulRegistrar, build_service_registrations
from freight_platform.health import ShutdownState, make_ready_view
from freight_platform.lifecycle import (
    DEFAULT_DRAIN_TIMEOUT,
    DEFAULT_PRE_DRAIN_WAIT,
    PROCESS_ROLES,
    RequestDrainGate,
    SharedShutdownState,
    ShutdownCoordinator,
    build_role_lifecycle,
    clear_shutdown_flag,
    validate_process_role,
)


class FakeRegistrar:
    def __init__(self, services: dict[str, bool] | None = None) -> None:
        self.calls: list[bool] = []
        self.services = (
            services if services is not None else {"svc-1": True, "svc-internal-1": True}
        )

    def stop(self, *, deregister: bool = True, join_timeout: float = 5.0) -> dict[str, bool]:
        self.calls.append(deregister)
        return dict(self.services) if deregister else {}


class TestOrderedShutdownSequence:
    def test_exact_ordered_lifecycle_and_default_timings(self):
        events: list[str] = []
        sleeps: list[float] = []
        state = ShutdownState()
        gate = RequestDrainGate(state)
        registrar = FakeRegistrar()

        coordinator = ShutdownCoordinator(
            state,
            registrar=registrar,
            gate=gate,
            sleep=lambda seconds: sleeps.append(seconds),
            on_event=events.append,
        )

        report = coordinator.shutdown()

        assert report.steps == (
            "begin_shutdown",
            "deregister",
            "ready_503",
            "pre_drain_wait",
            "drain",
            "complete",
        )
        assert events == list(report.steps)
        assert sleeps == [DEFAULT_PRE_DRAIN_WAIT] == [5.0]
        assert coordinator.drain_timeout == DEFAULT_DRAIN_TIMEOUT == 30.0
        assert state.is_shutting_down is True
        assert gate.is_closed is True
        assert registrar.calls == [True]
        assert report.deregistered == {"svc-1": True, "svc-internal-1": True}
        assert report.drained is True
        assert report.timed_out is False
        assert report.remaining_in_flight == 0
        assert report.registrar_stopped is True

    def test_report_marks_registrar_stopped_false_when_thread_still_alive(self):
        class StuckRegistrar:
            is_running = True

            def stop(self, *, deregister: bool = True, join_timeout: float = 5.0) -> dict:
                return {"svc-1": True, "svc-internal-1": True}

        coordinator = ShutdownCoordinator(
            ShutdownState(),
            registrar=StuckRegistrar(),
            sleep=lambda _: None,
        )
        report = coordinator.shutdown()
        assert report.registrar_stopped is False
        assert report.drained is True

    def test_repeated_shutdown_is_idempotent(self):
        events: list[str] = []
        registrar = FakeRegistrar()
        coordinator = ShutdownCoordinator(
            ShutdownState(),
            registrar=registrar,
            sleep=lambda _: None,
            on_event=events.append,
        )

        first = coordinator.shutdown()
        second = coordinator.shutdown()

        assert first == second
        assert registrar.calls == [True]
        assert events.count("deregister") == 1

    def test_consul_registrar_deregisters_both_public_and_internal(self):
        settings = PlatformSettings.load(
            {
                "INFRA_CONSUL_URL": "http://consul:8500",
                "INFRA_RABBITMQ_HOST": "rabbitmq",
                "INFRA_REDIS_HOST": "redis",
            }
        )
        services = build_service_registrations(
            settings, service_name="matching", instance="1", address="10.0.0.2"
        )
        deregistered: list[str] = []

        class StubClient:
            def list_services(self) -> dict:
                return {}

            def register(self, payload: dict) -> None:
                pass

            def deregister(self, service_id: str) -> None:
                deregistered.append(service_id)

        registrar = ConsulRegistrar(StubClient(), services)
        coordinator = ShutdownCoordinator(
            ShutdownState(),
            registrar=registrar,
            sleep=lambda _: None,
        )
        report = coordinator.shutdown()

        assert deregistered == ["matching-1", "matching-internal-1"]
        assert report.deregistered == {"matching-1": True, "matching-internal-1": True}


class TestMultiWorkerReadiness:
    def test_shared_shutdown_state_propagates_503_across_workers(
        self, tmp_path: Path, django_app_for_review
    ):
        from django.test import RequestFactory

        flag = tmp_path / "shutdown.flag"
        worker_a = SharedShutdownState(flag)
        worker_b = SharedShutdownState(flag)
        gate_b = RequestDrainGate(worker_b)

        ready_a = make_ready_view(worker_a, lambda: True)
        ready_b = make_ready_view(worker_b, lambda: True)
        rf = RequestFactory()

        assert ready_a(rf.get("/ready")).status_code == 200
        assert ready_b(rf.get("/ready")).status_code == 200
        assert gate_b.try_enter() is True
        gate_b.exit()

        worker_a.begin_shutdown()

        response_b = ready_b(rf.get("/ready"))
        assert response_b.status_code == 503
        assert json.loads(response_b.content) == {"status": "not_ready"}
        assert gate_b.try_enter() is False

    def test_clear_shutdown_flag_and_atomic_write_cleanup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        flag = tmp_path / "shutdown.flag"
        # Missing flag is a safe no-op.
        clear_shutdown_flag(flag)
        assert not flag.exists()

        # Simulate stale flag from previous crash, then clear before workers start.
        flag.write_text("stale\n", encoding="utf-8")
        clear_shutdown_flag(flag)
        assert not flag.exists()

        # Failed os.replace must clean up temporary files.
        def fail_replace(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr(os, "replace", fail_replace)
        state = SharedShutdownState(flag)
        state.begin_shutdown()
        assert list(tmp_path.glob("*.tmp")) == []
        assert not flag.exists()

    def test_shared_shutdown_flag_visible_across_subprocesses(self, tmp_path: Path):
        flag = tmp_path / "cross_proc.flag"
        platform_dir = str(Path(__file__).resolve().parents[1])
        script = (
            "import sys; "
            f"sys.path.insert(0, {platform_dir!r}); "
            "from freight_platform.lifecycle import SharedShutdownState; "
            f"s = SharedShutdownState({str(flag)!r}); "
            "print('DOWN' if s.is_shutting_down else 'UP')"
        )
        before = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
        assert before.stdout.strip() == "UP"

        SharedShutdownState(flag).begin_shutdown()
        after = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
        )
        assert after.stdout.strip() == "DOWN"


class TestRequestDraining:
    def test_new_requests_rejected_while_in_flight_finishes(self):
        state = ShutdownState()
        gate = RequestDrainGate(state)
        assert gate.try_enter() is True
        assert gate.in_flight == 1

        coordinator = ShutdownCoordinator(
            state,
            gate=gate,
            pre_drain_wait=0,
            drain_timeout=2.0,
        )

        # Finish the in-flight request shortly after shutdown begins.
        def finish_later():
            time.sleep(0.05)
            assert gate.try_enter() is False  # new work rejected during shutdown
            gate.exit()

        thread = threading.Thread(target=finish_later)
        thread.start()
        report = coordinator.shutdown()
        thread.join(timeout=1.0)

        assert report.drained is True
        assert report.timed_out is False
        assert report.remaining_in_flight == 0

    def test_drain_times_out_when_request_never_finishes(self):
        state = ShutdownState()
        gate = RequestDrainGate(state)
        assert gate.try_enter() is True

        coordinator = ShutdownCoordinator(
            state,
            gate=gate,
            pre_drain_wait=0,
            drain_timeout=0.05,
        )
        report = coordinator.shutdown()

        assert report.drained is False
        assert report.timed_out is True
        assert report.remaining_in_flight == 1
        gate.exit()
        assert gate.in_flight == 0

    def test_concurrent_drain_gate_admission_and_exit(self):
        gate = RequestDrainGate()
        admitted = 0
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker():
            nonlocal admitted
            barrier.wait()
            for _ in range(50):
                if gate.try_enter():
                    with lock:
                        admitted += 1
                    time.sleep(0.001)
                    gate.exit()

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        time.sleep(0.01)
        gate.close()
        drained = gate.wait_for_drain(timeout=2.0)
        for t in threads:
            t.join(timeout=2.0)

        assert drained is True
        assert gate.in_flight == 0
        assert gate.try_enter() is False
        assert admitted >= 0


class TestSignalHandlers:
    def test_install_signal_handlers_is_idempotent_and_restores(self):
        state = ShutdownState()
        registrar = FakeRegistrar()
        coordinator = ShutdownCoordinator(
            state,
            registrar=registrar,
            pre_drain_wait=0,
            drain_timeout=1.0,
        )
        original = signal.getsignal(signal.SIGTERM)
        restore = coordinator.install_signal_handlers((signal.SIGTERM,))
        installed = signal.getsignal(signal.SIGTERM)
        # Installing twice must not replace our handler with a nested wrapper.
        coordinator.install_signal_handlers((signal.SIGTERM,))
        assert signal.getsignal(signal.SIGTERM) is installed

        try:
            # Invoke the installed handler directly (Windows-safe SIGTERM simulation).
            installed(signal.SIGTERM, None)  # type: ignore[misc]
            deadline = time.monotonic() + 2.0
            while coordinator._report is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert coordinator._report is not None
            assert coordinator._report.steps[-1] == "complete"
            assert registrar.calls == [True]
        finally:
            restore()
        assert signal.getsignal(signal.SIGTERM) is original


class TestProcessRoles:
    @pytest.mark.parametrize("role", sorted(PROCESS_ROLES))
    def test_valid_roles_supported(self, role: str):
        assert validate_process_role(role) == role
        registrar = FakeRegistrar()
        gate = RequestDrainGate()
        coordinator = build_role_lifecycle(
            role,
            ShutdownState(),
            registrar=registrar,
            gate=gate,
            sleep=lambda _: None,
        )
        report = coordinator.shutdown()
        assert report.steps[-1] == "complete"
        if role == "web":
            assert coordinator.registrar is registrar
            assert coordinator.gate is gate
            assert registrar.calls == [True]
        else:
            # Non-web roles never attach web Consul registration or HTTP request gate.
            assert coordinator.registrar is None
            assert coordinator.gate is None
            assert registrar.calls == []

    def test_invalid_role_rejected(self):
        with pytest.raises(ValueError, match="role must be one of"):
            validate_process_role("migrate")
