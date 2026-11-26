"""Add nullable meaning proofs without rewriting historical sales or purchases."""

from parallel_databases import migration_database_name

from datetime import date, datetime
import json
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.release_migration
PREVIOUS_REVISION = "f05a2d819c37"
RECOVERY_REVISION = "a61e4b709c28"


def _structure(engine: sa.Engine, names: list[str]) -> str:
    inspector = sa.inspect(engine)
    return json.dumps({name: {
        "columns": inspector.get_columns(name), "indexes": inspector.get_indexes(name),
        "foreign_keys": inspector.get_foreign_keys(name), "primary_key": inspector.get_pk_constraint(name),
        "unique": inspector.get_unique_constraints(name), "checks": inspector.get_check_constraints(name),
    } for name in names}, default=str, sort_keys=True)


@pytest.mark.parametrize("reserve_meaning", [False, True])
def test_catalog_recovery_migration_is_additive_and_keeps_reserved_meanings(app, tmp_path: Path, reserve_meaning: bool):
    mysql = app.config["TEST_DB_KIND"] == "mysql"
    if mysql:
        from bafser.utils import get_mysql_url

        path = os.environ.get("TEST_MYSQL_MIGRATION_DBPATH")
        app_path = os.environ.get("TEST_MYSQL_DBPATH")
        assert path and app_path and path != app_path
        url = get_mysql_url(path)
        assert url.database == migration_database_name()
        assert url.database != get_mysql_url(app_path).database
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "catalog-recovery-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    revision = ScriptDirectory.from_config(config).get_revision(RECOVERY_REVISION)
    assert revision is not None and revision.down_revision == PREVIOUS_REVISION
    engine = sa.create_engine(url)

    def reset_migration_schema() -> None:
        # Only the distinct disposable schema fenced above may be destroyed.
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        metadata.drop_all(engine)

    try:
        if mysql:
            reset_migration_schema()
        command.upgrade(config, PREVIOUS_REVISION)
        previous = sa.MetaData()
        previous.reflect(bind=engine)
        sale = previous.tables["Sale"]
        preserved = sorted(set(previous.tables) - {"Sale"})
        structure_before = _structure(engine, preserved)
        sale_columns_before = sa.inspect(engine).get_columns("Sale")
        with engine.begin() as connection:
            connection.execute(previous.tables["User"].insert().values(
                id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Historical seller", helpNoticeBaseline=0,
            ))
            connection.execute(previous.tables["Event"].insert().values(
                id=1, deleted=False, name="Historical event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
                active=False, lastTicketNumber=0, lastTypeNumber=0,
            ))
            connection.execute(sale.insert().values(
                id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=datetime(2026, 11, 20, 12),
                enabled=False, catalogVersion=7, publishedVersion=6,
            ))
        with engine.connect() as connection:
            before_row = dict(connection.execute(sa.select(sale)).one()._mapping)

        command.upgrade(config, RECOVERY_REVISION)
        command.upgrade(config, RECOVERY_REVISION)
        columns_after = sa.inspect(engine).get_columns("Sale")
        assert json.dumps(columns_after[:len(sale_columns_before)], default=str, sort_keys=True) == json.dumps(
            sale_columns_before, default=str, sort_keys=True,
        )
        assert {column["name"]: column["nullable"] for column in columns_after[len(sale_columns_before):]} == {
            "catalogFingerprint": True, "catalogFingerprintVersion": True,
        }
        assert _structure(engine, preserved) == structure_before
        current = sa.Table("Sale", sa.MetaData(), autoload_with=engine)
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(sale)).one()._mapping) == before_row
            assert connection.execute(sa.select(current.c.catalogFingerprint, current.c.catalogFingerprintVersion)).one() == (None, None)
        if reserve_meaning:
            with engine.begin() as connection:
                connection.execute(current.update().values(catalogFingerprint="a" * 64, catalogFingerprintVersion=7))
            with pytest.raises(RuntimeError, match="Catalog meaning history"):
                command.downgrade(config, PREVIOUS_REVISION)
            assert {column["name"] for column in sa.inspect(engine).get_columns("Sale")} == set(current.c.keys())
        else:
            command.downgrade(config, PREVIOUS_REVISION)
            assert json.dumps(sa.inspect(engine).get_columns("Sale"), default=str, sort_keys=True) == json.dumps(
                sale_columns_before, default=str, sort_keys=True,
            )
            command.upgrade(config, RECOVERY_REVISION)
        assert _structure(engine, preserved) == structure_before
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(sale)).one()._mapping) == before_row
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == RECOVERY_REVISION
    finally:
        if mysql:
            reset_migration_schema()
        engine.dispose()
