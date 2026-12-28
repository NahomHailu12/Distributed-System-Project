"""Allow tests to run from the repository root without an editable install."""

import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(scope="module")
def outbox_pg():
    dsn = os.getenv("FREIGHT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set FREIGHT_TEST_POSTGRES_DSN for PostgreSQL tests")
    import django
    import psycopg2
    from django.apps import apps
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connections
    from django.test import override_settings
    from psycopg2.extensions import parse_dsn

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test",
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        )
    if not apps.ready:
        django.setup()
    schema = "outbox_test_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(f'CREATE SCHEMA "{schema}"')
    params = parse_dsn(dsn)
    alias = "outbox_test"
    config = connections.databases["default"].copy()
    config.update(
        ENGINE="django.db.backends.postgresql",
        NAME=params.get("dbname", "postgres"),
        USER=params.get("user", ""),
        PASSWORD=params.get("password", ""),
        HOST=params.get("host", ""),
        PORT=params.get("port", ""),
        OPTIONS={"options": f"-c search_path={schema}"},
    )
    connections.databases[alias] = config
    try:
        with override_settings(INSTALLED_APPS=["freight_platform.apps.FreightPlatformConfig"]):
            call_command("migrate", "freight_platform", database=alias, verbosity=0)
            yield alias
    finally:
        connections[alias].close()
        del connections[alias]
        del connections.databases[alias]
        with admin.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.fixture(autouse=True)
def clear_outbox_retry_cache():
    module = sys.modules.get("freight_platform.outbox")
    if module is not None:
        module._retry_deadlines.clear()
    yield
    module = sys.modules.get("freight_platform.outbox")
    if module is not None:
        module._retry_deadlines.clear()


_skips = []


def pytest_runtest_logreport(report):
    if report.skipped:
        _skips.append(report.nodeid)


def pytest_collectreport(report):
    if report.skipped:
        _skips.append(report.nodeid)


def pytest_sessionfinish(session, exitstatus):
    if os.getenv("FREIGHT_REQUIRE_INTEGRATION") == "1" and _skips:
        session.exitstatus = 1


@pytest.fixture
def django_app_for_review():
    import django
    from django.apps import apps
    from django.conf import settings
    from django.test import override_settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test",
            REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        )
    if not apps.ready:
        django.setup()
    with override_settings(INSTALLED_APPS=["freight_platform.apps.FreightPlatformConfig"]):
        yield
