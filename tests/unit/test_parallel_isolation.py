from __future__ import annotations

import pytest

from parallel_databases import configure_parallel_databases, isolate_database_path, migration_database_name


@pytest.mark.parametrize("path,worker", [
    ("user:password@localhost/production", "gw0"),
    ("user:password@localhost/db_test; DROP DATABASE x", "gw0"),
    ("user:password@localhost/db_test", "../../gw0"),
    ("db_test", "gw0"),
])
def test_parallel_schema_names_cannot_target_production_or_inject_sql(path: str, worker: str):
    with pytest.raises(ValueError):
        isolate_database_path(path, worker)


def test_parallel_workers_have_different_ordinary_and_migration_schemas():
    first = isolate_database_path("user:password@localhost/ticketsystem_test", "gw0")
    second = isolate_database_path("user:password@localhost/ticketsystem_test", "gw1")
    migration = isolate_database_path("user:password@localhost/ticketsystem_migration_test", "gw0")
    assert len({first, second, migration}) == 3
    assert first.endswith("/ticketsystem_test_gw0")


def test_parallel_mysql_requires_opt_in_before_database_access():
    environment = {"PYTEST_XDIST_WORKER": "gw0", "TEST_MYSQL_DBPATH": "user:password@localhost/ticketsystem_test"}
    with pytest.raises(ValueError, match="TICKETSYSTEM_TEST_PARALLEL_DBS"):
        configure_parallel_databases(environment)


def test_serial_runs_and_sqlite_need_no_extra_database_privileges():
    environment = {"TEST_MYSQL_DBPATH": "user:password@localhost/ticketsystem_test"}
    configure_parallel_databases(environment)
    assert environment == {"TEST_MYSQL_DBPATH": "user:password@localhost/ticketsystem_test"}
    configure_parallel_databases({"PYTEST_XDIST_WORKER": "gw0"})


def test_historical_migration_guard_uses_the_same_worker_schema(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    assert migration_database_name() == "ticketsystem_migration_test"
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    assert migration_database_name() == "ticketsystem_migration_test_gw2"
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "production")
    with pytest.raises(ValueError):
        migration_database_name()
