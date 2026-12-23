"""Exercise the additive release on occupied historical schemas, including rollback refusal."""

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
PREVIOUS_REVISION = "b9d20f7a6c31"
SALES_REVISION = "f7c0e8a62914"
SALES_TABLES = {"Sale", "PromoCode", "PromoCodeAlias", "Order", "OrderItem", "PaymentAttempt", "DeliveryPart", "BackgroundJob", "RateLimitBucket"}


@pytest.mark.parametrize("blocker", ["purchase", "system_author", "pending_job", "execution_history"])
def test_online_sales_migration_preserves_legacy_data_and_refuses_loss(app, tmp_path: Path, blocker: str):
    mysql = app.config["TEST_DB_KIND"] == "mysql"
    if mysql:
        from bafser.utils import get_mysql_url

        path = os.environ.get("TEST_MYSQL_MIGRATION_DBPATH")
        assert path and path != os.environ.get("TEST_MYSQL_DBPATH")
        url = get_mysql_url(path)
        assert url.database == migration_database_name()
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "sales-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    engine = sa.create_engine(url)
    created = datetime(2026, 11, 1, 12, 0)

    def structure():
        inspector = sa.inspect(engine)
        details = [
            inspector.get_indexes("Ticket"), inspector.get_foreign_keys("Ticket"),
            inspector.get_pk_constraint("Ticket"), inspector.get_unique_constraints("Ticket"),
        ]
        # Drivers can return unordered constraint/index lists.
        return [
            sorted(json.dumps(item, sort_keys=True) for item in detail) if isinstance(detail, list) else detail
            for detail in details
        ]

    try:
        if mysql:
            previous = sa.MetaData()
            previous.reflect(bind=engine)
            previous.drop_all(engine)
        command.upgrade(config, PREVIOUS_REVISION)
        legacy = sa.MetaData()
        legacy.reflect(bind=engine)
        old_ticket = legacy.tables["Ticket"]
        old_checkin = legacy.tables["TicketCheckin"]
        assert {"scanned", "scannedDate", "scannedById"} <= set(old_ticket.c.keys())
        old_structure = structure()
        with engine.begin() as connection:
            connection.execute(legacy.tables["User"].insert().values(
                id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Historical author", helpNoticeBaseline=0,
            ))
            connection.execute(legacy.tables["Event"].insert().values(
                id=1, deleted=False, name="Historical event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
                active=True, lastTicketNumber=1, lastTypeNumber=1,
            ))
            connection.execute(legacy.tables["TicketCategory"].insert().values(id=1, deleted=False, eventId=1, name="Category"))
            connection.execute(legacy.tables["TicketType"].insert().values(
                id=1, deleted=False, eventId=1, name="Variant", number=0, categoryId=1, daysKey="0", price=500, quantity=100,
            ))
            connection.execute(legacy.tables["EventDay"].insert().values(id=1, eventId=1, dayOffset=0))
            connection.execute(legacy.tables["TicketTypeDay"].insert().values(id=1, typeId=1, eventDayId=1))
            connection.execute(old_ticket.insert().values(
                id=1, deleted=False, createdDate=created, createdById=1, eventId=1, typeId=1, code="legacy-preserved",
                personName="Legacy visitor", personLink="legacy link", promocode="LEGACY", price=500,
                scanned=True, scannedDate=created, scannedById=1,
            ))
            connection.execute(old_checkin.insert().values(id=1, ticketId=1, eventDayId=1, checkedAt=created, checkedById=1))
            before = dict(connection.execute(sa.select(old_ticket)).one()._mapping)
            checkin_before = dict(connection.execute(sa.select(old_checkin)).one()._mapping)

        command.upgrade(config, SALES_REVISION)
        command.upgrade(config, SALES_REVISION)
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(old_ticket)).one()._mapping) == before
            assert dict(connection.execute(sa.select(old_checkin)).one()._mapping) == checkin_before
        current = sa.MetaData()
        current.reflect(bind=engine)
        assert SALES_TABLES <= current.tables.keys()
        assert set(old_ticket.c.keys()) <= set(current.tables["Ticket"].c.keys())
        assert current.tables["Ticket"].c.createdById.nullable is True
        assert current.tables["PromoCode"].c.expiresAt.nullable is True
        assert current.tables["PromoCodeAlias"].c.visualHash.nullable is False
        assert current.tables["PaymentAttempt"].c.startRequestId.nullable is False
        assert current.tables["PaymentAttempt"].c.gatewayFingerprint.nullable is False
        assert current.tables["PaymentAttempt"].c.dispatchedAt.nullable is True
        inspector = sa.inspect(engine)
        assert {"ix_background_job_ready", "ix_background_job_reference"} <= {idx["name"] for idx in inspector.get_indexes("BackgroundJob")}
        assert "ix_log_record_history" in {idx["name"] for idx in inspector.get_indexes("Log")}
        with engine.connect() as connection:
            assert not connection.execute(sa.select(current.tables["TicketType"].c.onlineSaleEnabled)).scalar_one()
            assert connection.execute(sa.select(current.tables["Ticket"].c.orderItemId)).scalar_one() is None
        assert any(fk["constrained_columns"] == ["scannedById"] for fk in sa.inspect(engine).get_foreign_keys("Ticket"))

        # Empty new tables permit rollback while preserving occupied old tickets.
        command.downgrade(config, PREVIOUS_REVISION)
        assert not SALES_TABLES.intersection(sa.inspect(engine).get_table_names())
        assert "ix_log_record_history" not in {idx["name"] for idx in sa.inspect(engine).get_indexes("Log")}
        assert structure() == old_structure
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(old_ticket)).one()._mapping) == before
            assert dict(connection.execute(sa.select(old_checkin)).one()._mapping) == checkin_before
        command.upgrade(config, SALES_REVISION)
        current = sa.MetaData()
        current.reflect(bind=engine)
        with engine.begin() as connection:
            if blocker == "purchase":
                connection.execute(current.tables["Sale"].insert().values(
                    id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=created,
                ))
                connection.execute(current.tables["Order"].insert().values(
                    id=1, saleId=1, publicRef="1" * 36, requestId="2" * 36, requestHash="3" * 64,
                    accessTokenHash=b"x" * 32, buyerEmail="buyer@example.test", total=500, createdAt=created,
                    expiresAt=created + timedelta(minutes=20), accessExpiresAt=created + timedelta(days=1),
                    paymentState="paid", reservationState="consumed", fulfillmentState="issued", paidAt=created, issuedAt=created,
                ))
                connection.execute(current.tables["OrderItem"].insert().values(
                    id=1, orderId=1, position=1, clientItemId="first", typeId=1, typeName="Variant", eventDate=date(2026, 12, 1),
                    dayOffsets=[0], personName="Buyer visitor", personLink="", basePrice=500, discountAmount=0, finalPrice=500,
                ))
                connection.execute(current.tables["PaymentAttempt"].insert().values(
                    id=1, orderId=1, number=1, merchantOrderId="4" * 32, expectedAmountKopecks=50000, createdAt=created,
                    startRequestId="5" * 36, gatewayFingerprint=b"g" * 32, dispatchedAt=created,
                    state="paid", activeSlot=None, bankOrderId="bank-test-id", paidAmountKopecks=50000,
                ))
            if blocker in ("purchase", "system_author"):
                connection.execute(current.tables["Ticket"].insert().values(
                    id=2, deleted=False, createdDate=created, createdById=None, eventId=1, typeId=1, code="system-ticket",
                    price=500, orderItemId=1 if blocker == "purchase" else None,
                ))
            else:
                connection.execute(current.tables["BackgroundJob"].insert().values(
                    kind="publish_catalog", referenceId=1, dedupeKey="publish_catalog:1",
                    runAfter=created, createdAt=created, updatedAt=created,
                    state="ready" if blocker == "pending_job" else "done",
                    lastStartedAt=created if blocker == "execution_history" else None,
                ))
        if blocker == "purchase":
            command.upgrade(config, "head")
            with engine.begin() as connection:
                assert connection.scalar(sa.text("SELECT reviewedRefundKopecks FROM `PaymentAttempt`")) == 0
                connection.execute(sa.text("UPDATE `PaymentAttempt` SET reviewedRefundKopecks = 100"))
            with pytest.raises(RuntimeError, match="Cannot discard operator refund reviews"):
                command.downgrade(config, SALES_REVISION)
            with engine.begin() as connection:
                connection.execute(sa.text("UPDATE `PaymentAttempt` SET reviewedRefundKopecks = 0"))
            command.downgrade(config, SALES_REVISION)
        with pytest.raises(RuntimeError, match="contain data|NULL system authors|sales work or execution history"):
            command.downgrade(config, PREVIOUS_REVISION)
        assert SALES_TABLES <= set(sa.inspect(engine).get_table_names())
        assert next(item for item in sa.inspect(engine).get_columns("Ticket") if item["name"] == "createdById")["nullable"] is True
        with engine.connect() as connection:
            version = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            assert version == SALES_REVISION
            assert dict(connection.execute(sa.select(old_ticket).where(old_ticket.c.id == 1)).one()._mapping) == before
            if blocker in ("purchase", "system_author"):
                system_ticket = current.tables["Ticket"]
                author_query = sa.select(system_ticket.c.createdById).where(system_ticket.c.id == 2)
                assert connection.execute(author_query).scalar_one() is None
            else:
                assert connection.execute(sa.select(current.tables["BackgroundJob"].c.referenceId)).scalar_one() == 1
            if blocker == "purchase":
                assert connection.execute(sa.select(current.tables["Order"].c.total)).scalar_one() == 500
                assert connection.execute(sa.select(current.tables["PaymentAttempt"].c.paidAmountKopecks)).scalar_one() == 50000
                position_query = sa.select(system_ticket.c.orderItemId).where(system_ticket.c.id == 2)
                assert connection.execute(position_query).scalar_one() == 1
    finally:
        engine.dispose()
