"""SIGTERM shutdown lifecycle, cross-worker readiness state, and request draining (LLD 8.11)."""

import logging
import os
import signal
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from freight_platform.health import ShutdownState

__all__ = [
    "DEFAULT_DRAIN_TIMEOUT",
    "DEFAULT_PRE_DRAIN_WAIT",
    "PROCESS_ROLES",
    "RequestDrainGate",
    "SharedShutdownState",
    "ShutdownCoordinator",
    "ShutdownReport",
    "StoppableRegistrar",
    "build_role_lifecycle",
    "clear_shutdown_flag",
    "validate_process_role",
]

logger = logging.getLogger(__name__)

DEFAULT_PRE_DRAIN_WAIT = 5.0
DEFAULT_DRAIN_TIMEOUT = 30.0
PROCESS_ROLES = frozenset({"web", "outbox", "consumer", "timers"})


class StoppableRegistrar(Protocol):
    """Minimal interface satisfied by ``freight_platform.consul.ConsulRegistrar``."""

    def stop(self, *, deregister: bool = True, join_timeout: float = 5.0) -> dict[str, bool]: ...


@dataclass(frozen=True)
class ShutdownReport:
    """Structured outcome of a graceful shutdown sequence."""

    steps: tuple[str, ...]
    deregistered: dict[str, bool]
    drained: bool
    remaining_in_flight: int
    timed_out: bool
    registrar_stopped: bool = True


def clear_shutdown_flag(flag_path: str | Path) -> None:
    """Remove a stale shared shutdown flag before starting worker processes.

    Call this strictly once during container/process startup before workers
    begin serving traffic—never during normal request handling or shutdown.
    Each container replica must use a private writable path (never a volume
    shared across replicas).
    """
    path = Path(flag_path)
    with suppress(FileNotFoundError):
        path.unlink()


class SharedShutdownState(ShutdownState):
    """ShutdownState coordinated across workers via an optional shared flag file.

    Subclasses T02's ``ShutdownState`` so existing ``make_ready_view()`` and
    ``health_urlpatterns()`` consumers observe shutdown consistently across
    separate Gunicorn workers or sibling OS processes. Each container replica
    must configure its own container-private writable ``flag_path``. Call
    ``clear_shutdown_flag(flag_path)`` once at container startup before workers
    start so a stale flag from a previous crash cannot leave the replica stuck
    in HTTP 503.
    """

    def __init__(self, flag_path: str | Path | None = None) -> None:
        super().__init__()
        self.flag_path = Path(flag_path) if flag_path is not None else None

    def begin_shutdown(self) -> None:
        super().begin_shutdown()
        if self.flag_path is not None:
            tmp_path: Path | None = None
            try:
                self.flag_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=self.flag_path.parent,
                    prefix=f".{self.flag_path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp:
                    tmp_path = Path(tmp.name)
                    tmp.write("shutdown\n")
                    tmp.flush()
                    os.fsync(tmp.fileno())
                with suppress(OSError):
                    os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, self.flag_path)
                tmp_path = None
            except OSError as exc:
                logger.warning("Failed to write shared shutdown flag %s: %s", self.flag_path, exc)
            finally:
                if tmp_path is not None:
                    with suppress(OSError):
                        tmp_path.unlink()

    @property
    def is_shutting_down(self) -> bool:
        if super().is_shutting_down:
            return True
        if self.flag_path is not None and self.flag_path.exists():
            super().begin_shutdown()
            return True
        return False


class RequestDrainGate:
    """Thread-safe admission gate that blocks new work while draining in-flight requests."""

    def __init__(self, shutdown_state: ShutdownState | None = None) -> None:
        self._cond = threading.Condition()
        self._closed = False
        self._in_flight = 0
        self._shutdown_state = shutdown_state

    @property
    def is_closed(self) -> bool:
        with self._cond:
            return self._closed or (
                self._shutdown_state is not None and self._shutdown_state.is_shutting_down
            )

    @property
    def in_flight(self) -> int:
        with self._cond:
            return self._in_flight

    def try_enter(self) -> bool:
        """Admit a new request if shutdown has not begun; return False otherwise."""
        with self._cond:
            if self._closed or (
                self._shutdown_state is not None and self._shutdown_state.is_shutting_down
            ):
                return False
            self._in_flight += 1
            return True

    def exit(self) -> None:
        """Mark one admitted request as finished and wake drain waiters when empty."""
        with self._cond:
            if self._in_flight > 0:
                self._in_flight -= 1
            if self._in_flight == 0:
                self._cond.notify_all()

    def close(self) -> None:
        """Stop admitting new requests without interrupting already admitted ones."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_for_drain(
        self,
        timeout: float = DEFAULT_DRAIN_TIMEOUT,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> bool:
        """Wait until all in-flight requests finish or ``timeout`` seconds elapse."""
        if timeout < 0:
            raise ValueError("timeout must be non-negative")
        deadline = clock() + timeout
        with self._cond:
            while self._in_flight > 0:
                remaining = deadline - clock()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True


class ShutdownCoordinator:
    """Coordinate ordered, idempotent graceful shutdown across platform process roles."""

    def __init__(
        self,
        shutdown_state: ShutdownState,
        *,
        registrar: StoppableRegistrar | None = None,
        gate: RequestDrainGate | None = None,
        pre_drain_wait: float = DEFAULT_PRE_DRAIN_WAIT,
        drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable[[str], None] | None = None,
    ) -> None:
        if pre_drain_wait < 0:
            raise ValueError("pre_drain_wait must be non-negative")
        if drain_timeout < 0:
            raise ValueError("drain_timeout must be non-negative")
        self.shutdown_state = shutdown_state
        self.registrar = registrar
        self.gate = gate
        self.pre_drain_wait = pre_drain_wait
        self.drain_timeout = drain_timeout
        self._sleep = sleep
        self._clock = clock
        self._on_event = on_event
        self._lock = threading.Lock()
        self._report: ShutdownReport | None = None
        self._previous_handlers: dict[int, Any] = {}
        self._signal_event = threading.Event()
        self._watcher: threading.Thread | None = None

    def _emit(self, steps: list[str], step: str) -> None:
        steps.append(step)
        if self._on_event is not None:
            self._on_event(step)

    def shutdown(self) -> ShutdownReport:
        """Execute the ordered shutdown sequence once; repeated calls return the cached report."""
        with self._lock:
            if self._report is not None:
                return self._report

            steps: list[str] = []

            # 1. Begin shutdown and stop accepting new work.
            self._emit(steps, "begin_shutdown")
            self.shutdown_state.begin_shutdown()
            if self.gate is not None:
                self.gate.close()

            # 2. Deregister both public and internal Consul registrations.
            self._emit(steps, "deregister")
            deregistered: dict[str, bool] = {}
            registrar_stopped = True
            if self.registrar is not None:
                try:
                    deregistered = self.registrar.stop(deregister=True)
                except Exception as exc:
                    logger.warning("Consul deregistration failed during shutdown: %s", exc)
                    registrar_stopped = False
                is_running = getattr(self.registrar, "is_running", None)
                if isinstance(is_running, bool) and is_running:
                    registrar_stopped = False

            # 3. Confirm readiness is now 503 via shutdown_state.
            self._emit(steps, "ready_503")

            # 4. Wait pre_drain_wait (default 5 seconds) before draining.
            self._emit(steps, "pre_drain_wait")
            if self.pre_drain_wait > 0:
                self._sleep(self.pre_drain_wait)

            # 5. Drain in-flight requests up to drain_timeout (default 30 seconds).
            self._emit(steps, "drain")
            if self.gate is not None:
                drained = self.gate.wait_for_drain(self.drain_timeout, clock=self._clock)
                remaining = self.gate.in_flight
            else:
                drained = True
                remaining = 0

            # 6. Complete cleanly after draining or timeout.
            self._emit(steps, "complete")
            self._report = ShutdownReport(
                steps=tuple(steps),
                deregistered=deregistered,
                drained=drained,
                remaining_in_flight=remaining,
                timed_out=not drained,
                registrar_stopped=registrar_stopped,
            )
            return self._report

    def install_signal_handlers(
        self,
        signals: Sequence[int] = (signal.SIGTERM,),
    ) -> Callable[[], None]:
        """Install idempotent signal handlers that trigger ``shutdown()`` off the signal stack."""
        installed: list[int] = []
        with self._lock:
            for sig in signals:
                if sig in self._previous_handlers:
                    continue
                previous = signal.getsignal(sig)
                self._previous_handlers[sig] = previous

                def _handler(_signum: int, _frame: Any) -> None:
                    self.shutdown_state.begin_shutdown()
                    if self.gate is not None:
                        self.gate.close()
                    self._signal_event.set()

                signal.signal(sig, _handler)
                installed.append(sig)

            if installed and (self._watcher is None or not self._watcher.is_alive()):
                self._watcher = threading.Thread(
                    target=self._watch_signal,
                    name="freight-shutdown-watcher",
                    daemon=True,
                )
                self._watcher.start()

        def restore() -> None:
            with self._lock:
                for sig, previous in list(self._previous_handlers.items()):
                    signal.signal(sig, previous)
                self._previous_handlers.clear()

        return restore

    def _watch_signal(self) -> None:
        self._signal_event.wait()
        self.shutdown()


def validate_process_role(role: str) -> str:
    """Validate one of the four LLD process roles: web, outbox, consumer, timers."""
    if not isinstance(role, str) or role not in PROCESS_ROLES:
        allowed = ", ".join(sorted(PROCESS_ROLES))
        raise ValueError(f"role must be one of: {allowed}")
    return role


def build_role_lifecycle(
    role: str,
    shutdown_state: ShutdownState,
    *,
    registrar: StoppableRegistrar | None = None,
    gate: RequestDrainGate | None = None,
    pre_drain_wait: float = DEFAULT_PRE_DRAIN_WAIT,
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    on_event: Callable[[str], None] | None = None,
) -> ShutdownCoordinator:
    """Create a ShutdownCoordinator scoped to the given process role.

    Non-``web`` roles (``outbox``, ``consumer``, ``timers``) do not attach a
    Consul web registrar or HTTP request drain gate even if passed accidentally.
    """
    validated = validate_process_role(role)
    is_web = validated == "web"
    return ShutdownCoordinator(
        shutdown_state,
        registrar=registrar if is_web else None,
        gate=gate if is_web else None,
        pre_drain_wait=pre_drain_wait,
        drain_timeout=drain_timeout,
        sleep=sleep,
        clock=clock,
        on_event=on_event,
    )
