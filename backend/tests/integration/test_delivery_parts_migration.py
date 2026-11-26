"""Add delivery history without rewriting purchases or permitting a lossy rollback."""

from __future__ import annotations

from parallel_databases import migration_database_name

from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
import pytest
import sqlalchemy as sa

if TYPE_CHECKING:
    from flask import Flask


pytestmark = pytest.mark.release_migration
PREVIOUS_REVISION = "e42b781c609d"
DELIVERY_REVISION = "f05a2d819c37"
NOW = datetime(2026, 11, 20, 12)


def _seed_purchase(connection: sa.Connection, metadata: sa.MetaData) -> None:
    tables = metadata.tables
    connection.execute(tables["User"].insert().values(
        id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Historical seller", helpNoticeBaseline=0,
    ))
    connection.execute(tables["Event"].insert().values(
        id=1, deleted=False, name="Historical event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
        active=False, lastTicketNumber=2, lastTypeNumber=1,
    ))
    connection.execute(tables["TicketCategory"].insert().values(id=1, deleted=False, eventId=1, name="Historical category"))
    connection.execute(tables["TicketType"].insert().values(
        id=1, deleted=False, eventId=1, name="Historical variant", number=1, categoryId=1,
        daysKey="0", price=500, quantity=100, onlineSaleEnabled=False,
    ))
    connection.execute(tables["Sale"].insert().values(
        id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=NOW, enabled=False, catalogVersion=7, publishedVersion=6,
    ))
    connection.execute(tables["Order"].insert().values(
        id=1, saleId=1, publicRef="1" * 36, requestId="2" * 36, requestHash="3" * 64,
        accessTokenHash=b"s" * 32, buyerEmail="historical@example.test", total=500,
        createdAt=NOW, expiresAt=NOW + timedelta(minutes=20), accessExpiresAt=NOW + timedelta(days=1),
        reservationState="consumed", paymentState="paid", fulfillmentState="issued", deliveryState="partial",
        paidAt=NOW + timedelta(minutes=1), issuedAt=NOW + timedelta(minutes=2), attentionCode="legacy_attention",
    ))
    connection.execute(tables["OrderItem"].insert().values(
        id=1, orderId=1, position=1, clientItemId="historical-visitor", typeId=1, typeName="Snapshot variant",
        eventDate=date(2026, 12, 1), dayOffsets=[0], personName="Original visitor", personLink="original link",
        basePrice=500, discountAmount=0, finalPrice=500,
    ))
    connection.execute(tables["PaymentAttempt"].insert().values(
        id=1, orderId=1, number=1, merchantOrderId="4" * 32, expectedAmountKopecks=50000,
        createdAt=NOW, state="paid", activeSlot=None, bankOrderId="historical-bank-id", paidAmountKopecks=50000,
        startRequestId="11111111-1111-4111-8111-111111111111", gatewayFingerprint=b"p" * 32,
        dispatchedAt=NOW + timedelta(seconds=1),
    ))
    connection.execute(tables["Ticket"].insert().values(
        id=1, deleted=True, createdDate=NOW, createdById=1, eventId=1, typeId=1, code="legacy-manual",
        updatedDate=NOW + timedelta(minutes=3), updatedById=1, personName="Legacy visitor", personLink="legacy link",
        promocode="LEGACY", price=450, authOnPltf=True, scanned=True, scannedDate=NOW, scannedById=1,
        merchIssuedAt=NOW, merchIssuedById=1,
    ))
    connection.execute(tables["Ticket"].insert().values(
        id=2, deleted=False, createdDate=NOW + timedelta(minutes=2), createdById=None, eventId=1, typeId=1,
        code="legacy-online", orderItemId=1, personName="Corrected visitor", personLink="corrected link", price=500, promocode="",
    ))
    connection.execute(tables["BackgroundJob"].insert().values(
        id=1, kind="deliver_order", referenceId=1, dedupeKey="deliver_order:1", state="ready",
        runAfter=NOW, createdAt=NOW, updatedAt=NOW, generation=2, attempts=1, lastErrorCode="smtp_unavailable",
    ))


def _structure(engine: sa.Engine, names: tuple[str, ...]) -> str:
    inspector = sa.inspect(engine)
    return json.dumps({name: {
        "columns": inspector.get_columns(name), "indexes": inspector.get_indexes(name),
        "foreign_keys": inspector.get_foreign_keys(name), "primary_key": inspector.get_pk_constraint(name),
        "unique": inspector.get_unique_constraints(name), "checks": inspector.get_check_constraints(name),
    } for name in names}, default=str, sort_keys=True)


def _rows(engine: sa.Engine, metadata: sa.MetaData) -> dict[str, list[dict[str, object]]]:
    with engine.connect() as connection:
        return {
            name: [dict(row._mapping) for row in connection.execute(sa.select(table).order_by(*table.primary_key.columns))]
            for name, table in metadata.tables.items() if name != "alembic_version"
        }


@pytest.mark.parametrize("kind", ["empty", "legacy", "ready", "sending", "sent", "failed", "skipped", "superseded"])
def test_delivery_migration_preserves_existing_schema_and_refuses_any_used_history(app: Flask, tmp_path: Path, kind: str):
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
        url = sa.URL.create("sqlite", database=str(tmp_path / "delivery-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    revision = ScriptDirectory.from_config(config).get_revision(DELIVERY_REVISION)
    assert revision is not None and revision.down_revision == PREVIOUS_REVISION
    engine = sa.create_engine(url)

    def reset_migration_schema() -> None:
        # The only shared schema this test may destroy is fenced above, and must
        # differ from both the application's test schema and every user schema.
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        metadata.drop_all(engine)

    try:
        if mysql:
            reset_migration_schema()
        command.upgrade(config, PREVIOUS_REVISION)
        previous = sa.MetaData()
        previous.reflect(bind=engine)
        # These obsolete scanner columns still exist in historical schemas.
        # Delivery must leave them and every other purchase column untouched.
        assert {"scanned", "scannedDate", "scannedById", "orderItemId"} <= set(previous.tables["Ticket"].c.keys())
        prior_tables = set(previous.tables)
        preserved = ("Order", "OrderItem", "PaymentAttempt", "Ticket", "BackgroundJob")
        structure_before = _structure(engine, preserved)
        if kind != "empty":
            with engine.begin() as connection:
                _seed_purchase(connection, previous)
        rows_before = _rows(engine, previous)

        command.upgrade(config, DELIVERY_REVISION)
        command.upgrade(config, DELIVERY_REVISION)
        assert set(sa.inspect(engine).get_table_names()) == prior_tables | {"DeliveryPart"}
        assert _structure(engine, preserved) == structure_before
        assert _rows(engine, previous) == rows_before
        current = sa.MetaData()
        current.reflect(bind=engine)
        parts = current.tables["DeliveryPart"]
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == DELIVERY_REVISION
            assert connection.execute(sa.select(sa.func.count()).select_from(parts)).scalar_one() == 0

        if kind in ("empty", "legacy"):
            command.downgrade(config, PREVIOUS_REVISION)
            assert set(sa.inspect(engine).get_table_names()) == prior_tables
            assert _structure(engine, preserved) == structure_before
            assert _rows(engine, previous) == rows_before
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == PREVIOUS_REVISION
            command.upgrade(config, DELIVERY_REVISION)
        else:
            terminal = kind in ("sent", "skipped", "superseded")
            values: dict[str, object] = {
                "id": 1, "orderId": 1, "batchNumber": 1, "partNumber": 1, "partCount": 1,
                "ticketIds": [2], "messageId": "<historical-delivery@example.test>", "source": "initial",
                "createdAt": NOW, "updatedAt": NOW, "runAfter": NOW, "state": kind,
                "attempts": 1 if kind != "ready" else 0, "completedAt": NOW if terminal else None,
                "leaseToken": "1" * 36 if kind == "sending" else None,
                "leaseUntil": NOW + timedelta(minutes=2) if kind == "sending" else None,
                "lastErrorCode": "smtp_unavailable" if kind == "failed" else None,
            }
            if kind == "sent":
                values.update(sentAt=NOW, sentTicketIds=[2])
            with engine.begin() as connection:
                connection.execute(parts.insert().values(**values))
            with engine.connect() as connection:
                before_part = dict(connection.execute(sa.select(parts)).one()._mapping)
                assert connection.execute(sa.select(parts.c.sentTicketIds.is_(None))).scalar_one() is (kind != "sent")
            part_structure = _structure(engine, ("DeliveryPart",))
            ddl: list[str] = []

            def record_ddl(
                connection: sa.Connection, cursor: object, statement: str, parameters: object, context: object, executemany: bool,
            ) -> None:
                if statement.lstrip().split(None, 1)[0].upper() in {"ALTER", "CREATE", "DROP", "RENAME", "TRUNCATE"}:
                    ddl.append(statement)

            # Alembic owns another Engine, so listen on the public Engine class
            # only during this downgrade and remove the listener even on error.
            sa.event.listen(sa.engine.Engine, "before_cursor_execute", record_ddl)
            try:
                with pytest.raises(RuntimeError, match="delivery history"):
                    command.downgrade(config, PREVIOUS_REVISION)
            finally:
                sa.event.remove(sa.engine.Engine, "before_cursor_execute", record_ddl)
            assert ddl == []
            assert _structure(engine, ("DeliveryPart",)) == part_structure
            with engine.connect() as connection:
                assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == DELIVERY_REVISION
                assert dict(connection.execute(sa.select(parts)).one()._mapping) == before_part

        assert _structure(engine, preserved) == structure_before
        assert _rows(engine, previous) == rows_before
        with engine.connect() as connection:
            assert connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one() == DELIVERY_REVISION
    finally:
        if mysql:
            reset_migration_schema()
        engine.dispose()
