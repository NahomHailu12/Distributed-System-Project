"""Metrics bounds and migration command behavior."""

from io import StringIO
from types import SimpleNamespace

import pytest
from freight_platform.metrics import PlatformMetrics
from prometheus_client import CollectorRegistry, generate_latest


def test_metrics_bound_untrusted_labels():
    registry = CollectorRegistry()
    metrics = PlatformMetrics(
        "matching",
        routes={"loads/"},
        callers={"escrow"},
        targets={"escrow"},
        instances={"escrow-1"},
        registry=registry,
    )
    metrics.record_http("loads/secret-id", "GET", 200, "secret-user", 0.1)
    metrics.record_upstream("escrow", 503, 0.2, retries=1)
    metrics.record_upstream("escrow", "timeout", 0.3)
    metrics.set_breaker("escrow", 2)
    metrics.set_replica("escrow", "escrow-1", False)
    metrics.record_retry("escrow.q.in")
    metrics.set_queue_depth("escrow.q.in", "retry", 4)
    metrics.record_edge("denied", 0.1)
    metrics.bind_jwks_cache(SimpleNamespace(age_seconds=lambda: 12.0))
    with metrics.time_event("escrow.q.in"):
        pass
    with pytest.raises(RuntimeError), metrics.time_event("escrow.q.in"):
        raise RuntimeError("failed")
    with pytest.raises(ValueError):
        metrics.set_replica("escrow", "user-secret", True)
    with pytest.raises(ValueError):
        metrics.record_upstream("user-secret", 200, 0.1)
    output = generate_latest(registry).decode()
    assert 'route="other"' in output and 'caller="other"' in output
    assert "secret" not in output
    assert "upstream_retries_total 1.0" in output
    assert "event_processing_seconds_count" in output
    assert "jwks_age_seconds 12.0" in output


def test_migration_is_idempotent_and_discovers_tables(outbox_pg):
    from django.core.management import call_command
    from django.db import connections

    output = StringIO()
    call_command("platform_migrate", database=outbox_pg, stdout=output, verbosity=1)
    assert "No migrations to apply" in output.getvalue()
    with connections[outbox_pg].cursor() as cursor:
        tables = set(connections[outbox_pg].introspection.table_names(cursor))
    assert {"outbox", "processed_events", "audit_log", "idempotency_keys"} <= tables
    call_command("makemigrations", "freight_platform", check=True, dry_run=True, verbosity=0)


def test_failed_postgres_migration_rolls_back_ddl(outbox_pg):
    from django.db import DatabaseError, connections
    from django.db.migrations import Migration, RunSQL
    from django.db.migrations.executor import MigrationExecutor

    connection = connections[outbox_pg]
    executor = MigrationExecutor(connection)
    migration = Migration("test_failure", "freight_platform")
    migration.operations = [
        RunSQL("CREATE TABLE failed_migration_probe (id integer)"),
        RunSQL("SELECT * FROM missing_migration_probe"),
    ]
    with pytest.raises(DatabaseError):
        executor.apply_migration(executor.loader.project_state(), migration)
    with connection.cursor() as cursor:
        assert "failed_migration_probe" not in connection.introspection.table_names(cursor)


def test_migration_guard_preserves_shared_tables_on_reverse(outbox_pg):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    from django.db import connections

    with pytest.raises(CommandError, match="Forward-only"):
        call_command("migrate", "freight_platform", "zero", database=outbox_pg, verbosity=0)
    with connections[outbox_pg].cursor() as cursor:
        tables = set(connections[outbox_pg].introspection.table_names(cursor))
        assert {"outbox", "audit_log", "processed_events", "idempotency_keys"} <= tables


def test_migration_failure_propagates(monkeypatch):
    from types import SimpleNamespace

    from freight_platform.management.commands import platform_migrate

    def fail(*args, **kwargs):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(platform_migrate, "call_command", fail)
    monkeypatch.setattr(
        platform_migrate, "connections", {"default": SimpleNamespace(vendor="postgresql")}
    )
    with pytest.raises(RuntimeError, match="migration failed"):
        platform_migrate.Command().handle(database="default", verbosity=0)


def test_migration_rejects_other_databases(monkeypatch):
    from django.core.management.base import CommandError
    from freight_platform.management.commands import platform_migrate

    monkeypatch.setattr(
        platform_migrate, "connections", {"default": SimpleNamespace(vendor="sqlite")}
    )
    with pytest.raises(CommandError, match="PostgreSQL"):
        platform_migrate.Command().handle(database="default")


def test_existing_initial_install_upgrades(outbox_pg):
    from django.core.management import call_command
    from django.db import connections
    from django.db.migrations.recorder import MigrationRecorder

    recorder = MigrationRecorder(connections[outbox_pg])
    applied = recorder.applied_migrations()
    assert ("freight_platform", "0001_initial") in applied
    assert ("freight_platform", "0002_forward_only") in applied
    assert ("freight_platform", "0003_idempotency_resource") in applied
    recorder.record_unapplied("freight_platform", "0003_idempotency_resource")
    recorder.record_unapplied("freight_platform", "0002_forward_only")
    with connections[outbox_pg].cursor() as cursor:
        cursor.execute("ALTER TABLE idempotency_keys DROP COLUMN resource_id")
    try:
        call_command("migrate", "freight_platform", database=outbox_pg, verbosity=0)
        applied = recorder.applied_migrations()
        assert ("freight_platform", "0002_forward_only") in applied
        assert ("freight_platform", "0003_idempotency_resource") in applied
    finally:
        with connections[outbox_pg].cursor() as cursor:
            cursor.execute("ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS resource_id text")
        applied = recorder.applied_migrations()
        for migration in ("0002_forward_only", "0003_idempotency_resource"):
            if ("freight_platform", migration) not in applied:
                recorder.record_applied("freight_platform", migration)
