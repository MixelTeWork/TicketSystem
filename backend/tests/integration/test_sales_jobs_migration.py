"""Keep occupied sales/legacy schemas intact and refuse removal of unfinished work."""

from parallel_databases import migration_database_name

import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.release_migration
PREVIOUS_REVISION = "c2e73a19d804"
JOBS_REVISION = "d870ac42e915"
JOB_TABLES = {"BackgroundJob", "RateLimitBucket"}
NOW = datetime(2026, 11, 19, 12)


@pytest.mark.parametrize("state", ["empty", "ready", "leased", "done"])
def test_sales_jobs_migration_preserves_data_and_guards_pending_work(app, tmp_path: Path, state: str):
    mysql = app.config["TEST_DB_KIND"] == "mysql"
    if mysql:
        from bafser.utils import get_mysql_url

        path = os.environ.get("TEST_MYSQL_MIGRATION_DBPATH")
        assert path and path != os.environ.get("TEST_MYSQL_DBPATH")
        url = get_mysql_url(path)
        assert url.database == migration_database_name()
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "jobs-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    engine = sa.create_engine(url)

    def reset_migration_schema():
        # This schema is fenced above and is never the application's test schema.
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        metadata.drop_all(engine)

    def ticket_structure():
        inspector = sa.inspect(engine)
        result = {
            "columns": [{"name": column["name"], "type": str(column["type"]), "nullable": column["nullable"]}
                        for column in inspector.get_columns("Ticket")],
            "indexes": inspector.get_indexes("Ticket"),
            "foreign_keys": inspector.get_foreign_keys("Ticket"),
            "primary_key": inspector.get_pk_constraint("Ticket"),
            "unique": inspector.get_unique_constraints("Ticket"),
        }
        return json.dumps(result, sort_keys=True)

    try:
        if mysql:
            reset_migration_schema()
        command.upgrade(config, PREVIOUS_REVISION)
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        ticket = metadata.tables["Ticket"]
        assert {"scanned", "scannedDate", "scannedById", "orderItemId"} <= set(ticket.c.keys())
        before_structure = ticket_structure()
        with engine.begin() as connection:
            connection.execute(metadata.tables["User"].insert().values(
                id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Historical author", helpNoticeBaseline=0,
            ))
            connection.execute(metadata.tables["Event"].insert().values(
                id=1, deleted=False, name="Historical event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
                active=True, lastTicketNumber=1, lastTypeNumber=1,
            ))
            connection.execute(metadata.tables["TicketCategory"].insert().values(id=1, deleted=False, eventId=1, name="Category"))
            connection.execute(metadata.tables["TicketType"].insert().values(
                id=1, deleted=False, eventId=1, name="Variant", number=0, categoryId=1, daysKey="0", price=500, quantity=100,
                onlineSaleEnabled=True,
            ))
            connection.execute(metadata.tables["Sale"].insert().values(
                id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=NOW, enabled=True, catalogVersion=7, publishedVersion=6,
            ))
            connection.execute(ticket.insert().values(
                id=1, deleted=False, createdDate=NOW, createdById=1, eventId=1, typeId=1, code="legacy-preserved",
                personName="Legacy visitor", personLink="legacy link", promocode="LEGACY", price=500,
                scanned=True, scannedDate=NOW, scannedById=1,
            ))
            before_ticket = dict(connection.execute(sa.select(ticket)).one()._mapping)
            before_sale = dict(connection.execute(sa.select(metadata.tables["Sale"])).one()._mapping)

        command.upgrade(config, JOBS_REVISION)
        command.upgrade(config, JOBS_REVISION)
        inspector = sa.inspect(engine)
        assert JOB_TABLES <= set(inspector.get_table_names())
        assert ticket_structure() == before_structure
        current = sa.MetaData()
        current.reflect(bind=engine)
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == JOBS_REVISION
            assert dict(connection.execute(sa.select(ticket)).one()._mapping) == before_ticket
            assert dict(connection.execute(sa.select(metadata.tables["Sale"])).one()._mapping) == before_sale

        with engine.begin() as connection:
            connection.execute(current.tables["RateLimitBucket"].insert().values(
                bucketKey=b"x" * 32, expiresAt=NOW + timedelta(minutes=1), count=2,
            ))
            if state != "empty":
                connection.execute(current.tables["BackgroundJob"].insert().values(
                    kind="publish_catalog", referenceId=1, dedupeKey="publish_catalog:1", state=state,
                    runAfter=NOW, createdAt=NOW, updatedAt=NOW, generation=1, attempts=1 if state == "leased" else 0,
                    leaseToken="1" * 36 if state == "leased" else None,
                    leaseUntil=NOW + timedelta(minutes=2) if state == "leased" else None,
                    claimedGeneration=1 if state == "leased" else None,
                ))

        if state in ("ready", "leased"):
            with pytest.raises(RuntimeError, match="Pending sales jobs"):
                command.downgrade(config, PREVIOUS_REVISION)
            assert JOB_TABLES <= set(sa.inspect(engine).get_table_names())
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == JOBS_REVISION
                assert connection.execute(sa.select(current.tables["BackgroundJob"].c.state)).scalar_one() == state
                assert connection.execute(sa.select(current.tables["RateLimitBucket"].c.count)).scalar_one() == 2
        else:
            command.downgrade(config, PREVIOUS_REVISION)
            assert not JOB_TABLES.intersection(sa.inspect(engine).get_table_names())
            command.upgrade(config, JOBS_REVISION)
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == JOBS_REVISION

        assert ticket_structure() == before_structure
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(ticket)).one()._mapping) == before_ticket
            assert dict(connection.execute(sa.select(metadata.tables["Sale"])).one()._mapping) == before_sale
    finally:
        if mysql:
            reset_migration_schema()
        engine.dispose()
