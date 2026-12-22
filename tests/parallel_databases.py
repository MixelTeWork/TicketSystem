"""Optional per-worker MySQL isolation for explicitly parallel test runs."""

from __future__ import annotations

import os
import re
from collections.abc import MutableMapping


def migration_database_name() -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master":
        return "ticketsystem_migration_test"
    return isolate_database_path("test-server/ticketsystem_migration_test", worker).rsplit("/", 1)[1]


def isolate_database_path(path: str, worker: str) -> str:
    if re.fullmatch(r"gw[0-9]+", worker) is None:
        raise ValueError("Unexpected pytest worker identifier")
    server, separator, database = path.rpartition("/")
    if not separator or not server or re.fullmatch(r"[A-Za-z0-9_]+_test", database) is None:
        raise ValueError("Parallel MySQL tests require a database ending in _test")
    isolated = f"{database}_{worker}"
    if len(isolated) > 64:
        raise ValueError("The isolated database name exceeds the MySQL limit")
    return f"{server}/{isolated}"


def configure_parallel_databases(environment: MutableMapping[str, str]) -> None:
    """Create worker databases only with the explicit test-only opt-in.

    Storage and SQLite paths already come from process-local pytest temporary
    directories. MySQL needs separate schemas for both ordinary and migration
    tests. Never infer permission to create schemas from an ordinary DBPATH.
    """
    worker = environment.get("PYTEST_XDIST_WORKER")
    if not worker or worker == "master" or not environment.get("TEST_MYSQL_DBPATH"):
        return
    if environment.get("TICKETSYSTEM_TEST_PARALLEL_DBS") != "1":
        raise ValueError("Set TICKETSYSTEM_TEST_PARALLEL_DBS=1 for isolated parallel MySQL tests")
    paths = {}
    for key in ("TEST_MYSQL_DBPATH", "TEST_MYSQL_MIGRATION_DBPATH"):
        if value := environment.get(key):
            paths[key] = isolate_database_path(value, worker)
    if len(paths) == 2 and paths["TEST_MYSQL_DBPATH"] == paths["TEST_MYSQL_MIGRATION_DBPATH"]:
        raise ValueError("The migration database must differ from the ordinary test database")

    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import NullPool

    for key, path in paths.items():
        server, database = path.rsplit("/", 1)
        engine = create_engine(f"mysql+pymysql://{server}/", poolclass=NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(text(f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
        finally:
            engine.dispose()
        environment[key] = path
    environment["DBPATH"] = paths["TEST_MYSQL_DBPATH"]
