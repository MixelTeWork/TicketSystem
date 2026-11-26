"""Keep legacy payment facts and refuse lossy rollback before any schema change."""

from parallel_databases import migration_database_name

from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.release_migration
PREVIOUS_REVISION = "d870ac42e915"
DISPATCH_REVISION = "e42b781c609d"
NOW = datetime(2026, 11, 20, 12)
NEW_COLUMNS = {"startRequestId", "gatewayFingerprint", "dispatchedAt"}


@pytest.mark.parametrize("kind", ["empty", "legacy", "new_intent"])
def test_payment_dispatch_migration_keeps_history_and_guards_downgrade(app, tmp_path: Path, kind: str):
    mysql = app.config["TEST_DB_KIND"] == "mysql"
    if mysql:
        from bafser.utils import get_mysql_url

        path = os.environ.get("TEST_MYSQL_MIGRATION_DBPATH")
        assert path and path != os.environ.get("TEST_MYSQL_DBPATH")
        url = get_mysql_url(path)
        assert url.database == migration_database_name()
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "dispatch-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    engine = sa.create_engine(url)

    def reset():
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        metadata.drop_all(engine)

    def ticket_structure():
        inspector = sa.inspect(engine)
        return json.dumps({
            "columns": inspector.get_columns("Ticket"), "indexes": inspector.get_indexes("Ticket"),
            "foreign_keys": inspector.get_foreign_keys("Ticket"), "unique": inspector.get_unique_constraints("Ticket"),
        }, default=str, sort_keys=True)

    try:
        if mysql:
            reset()
        command.upgrade(config, PREVIOUS_REVISION)
        previous = sa.MetaData()
        previous.reflect(bind=engine)
        original_structure = ticket_structure()
        if kind != "empty":
            with engine.begin() as connection:
                connection.execute(previous.tables["User"].insert().values(
                    id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Historical seller", helpNoticeBaseline=0,
                ))
                connection.execute(previous.tables["Event"].insert().values(
                    id=1, deleted=False, name="Historical event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
                    active=False, lastTicketNumber=1, lastTypeNumber=1,
                ))
                connection.execute(previous.tables["Sale"].insert().values(
                    id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=NOW, enabled=False, catalogVersion=1, publishedVersion=0,
                ))
                connection.execute(previous.tables["Order"].insert().values(
                    id=1, saleId=1, publicRef="1" * 36, requestId="2" * 36, requestHash="3" * 64,
                    accessTokenHash=b"s" * 32, buyerEmail="historical@example.test", total=100,
                    createdAt=NOW, expiresAt=NOW + timedelta(minutes=20), accessExpiresAt=NOW + timedelta(days=1),
                ))
                connection.execute(previous.tables["PaymentAttempt"].insert().values(
                    id=1, orderId=1, number=1, merchantOrderId="4" * 32, expectedAmountKopecks=10000,
                    createdAt=NOW, state="pending", activeSlot=1, bankOrderId="historical-bank-id",
                ))
        names = ("User", "Event", "Sale", "Order", "PaymentAttempt", "Ticket")
        with engine.connect() as connection:
            originals = {name: [dict(row._mapping) for row in connection.execute(sa.select(previous.tables[name]))] for name in names}
        command.upgrade(config, DISPATCH_REVISION)
        command.upgrade(config, DISPATCH_REVISION)
        inspector = sa.inspect(engine)
        added = {column["name"]: column for column in inspector.get_columns("PaymentAttempt") if column["name"] in NEW_COLUMNS}
        assert set(added) == NEW_COLUMNS and all(column["nullable"] for column in added.values())
        assert any(item["column_names"] == ["orderId", "startRequestId"] for item in inspector.get_unique_constraints("PaymentAttempt"))
        assert ticket_structure() == original_structure
        current = sa.MetaData()
        current.reflect(bind=engine)
        with engine.connect() as connection:
            for name in names:
                assert [dict(row._mapping) for row in connection.execute(sa.select(previous.tables[name]))] == originals[name]
            if kind != "empty":
                row = connection.execute(sa.select(current.tables["PaymentAttempt"])).one()._mapping
                assert all(row[field] is None for field in NEW_COLUMNS)

        if kind == "new_intent":
            with engine.begin() as connection:
                connection.execute(current.tables["PaymentAttempt"].update().where(current.tables["PaymentAttempt"].c.id == 1).values(
                    startRequestId="11111111-1111-4111-8111-111111111111", gatewayFingerprint=b"p" * 32,
                    dispatchedAt=NOW + timedelta(seconds=1),
                ))
            with pytest.raises(RuntimeError, match="dispatch history"):
                command.downgrade(config, PREVIOUS_REVISION)
            assert NEW_COLUMNS <= {column["name"] for column in sa.inspect(engine).get_columns("PaymentAttempt")}
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == DISPATCH_REVISION
                assert connection.execute(sa.select(current.tables["PaymentAttempt"].c.gatewayFingerprint)).scalar_one() == b"p" * 32
        else:
            command.downgrade(config, PREVIOUS_REVISION)
            assert not NEW_COLUMNS.intersection(column["name"] for column in sa.inspect(engine).get_columns("PaymentAttempt"))
            with engine.connect() as connection:
                for name in names:
                    assert [dict(row._mapping) for row in connection.execute(sa.select(previous.tables[name]))] == originals[name]
            command.upgrade(config, DISPATCH_REVISION)
        assert ticket_structure() == original_structure
    finally:
        if mysql:
            reset()
        engine.dispose()
