"""Preserve monetary history and distinguish exhausted jobs during upgrade."""

from parallel_databases import migration_database_name

from datetime import date, datetime, timedelta
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.release_migration
PREVIOUS_REVISION = "a61e4b709c28"
REVIEW_REVISION = "a71f09d5c832"
NOW = datetime(2026, 11, 25, 12)


@pytest.mark.parametrize("history", ["unused", "bank", "timing"])
def test_financial_diagnostics_migration_preserves_money_and_failure_meaning(app, tmp_path: Path, history: str):
    mysql = app.config["TEST_DB_KIND"] == "mysql"
    if mysql:
        from bafser.utils import get_mysql_url

        path = os.environ.get("TEST_MYSQL_MIGRATION_DBPATH")
        assert path and path != os.environ.get("TEST_MYSQL_DBPATH")
        url = get_mysql_url(path)
        assert url.database == migration_database_name()
    else:
        url = sa.URL.create("sqlite", database=str(tmp_path / "financial-review-migration.db"))
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    config.set_main_option("issqlite", "0" if mysql else "1")
    config.set_main_option("sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%"))
    engine = sa.create_engine(url)

    def reset():
        metadata = sa.MetaData()
        metadata.reflect(bind=engine)
        metadata.drop_all(engine)

    try:
        if mysql:
            reset()
        command.upgrade(config, PREVIOUS_REVISION)
        previous = sa.MetaData()
        previous.reflect(bind=engine)
        with engine.begin() as connection:
            connection.execute(previous.tables["User"].insert().values(
                id=1, deleted=False, login="legacy", password="historical-fake-hash", name="Seller", helpNoticeBaseline=0,
            ))
            connection.execute(previous.tables["Event"].insert().values(
                id=1, deleted=False, name="Event", date=date(2026, 12, 1), endDate=date(2026, 12, 1),
                active=False, lastTicketNumber=0, lastTypeNumber=0,
            ))
            connection.execute(previous.tables["Sale"].insert().values(
                id=1, eventId=1, sellerId=1, publicKey="1" * 32, createdAt=NOW, enabled=False, catalogVersion=1, publishedVersion=0,
            ))
            connection.execute(previous.tables["Order"].insert().values(
                id=1, saleId=1, publicRef="1" * 36, requestId="2" * 36, requestHash="3" * 64,
                accessTokenHash=b"s" * 32, buyerEmail="historical@example.test", total=100,
                createdAt=NOW, expiresAt=NOW + timedelta(minutes=20), accessExpiresAt=NOW + timedelta(days=1),
                paymentState="paid", paidAt=NOW,
            ))
            connection.execute(previous.tables["PaymentAttempt"].insert().values(
                id=1, orderId=1, number=1, merchantOrderId="4" * 32, expectedAmountKopecks=10000,
                createdAt=NOW, state="paid", activeSlot=None, bankOrderId="legacy-bank",
                paidAmountKopecks=10000, refundedAmountKopecks=0, checkedAt=NOW,
                startRequestId="5" * 36, gatewayFingerprint=b"p" * 32, dispatchedAt=NOW,
            ))
            for identifier, error in ((1, "bank_unavailable"), (2, None)):
                connection.execute(previous.tables["BackgroundJob"].insert().values(
                    id=identifier, kind="reconcile_payment", referenceId=identifier, dedupeKey=f"reconcile_payment:{identifier}",
                    runAfter=NOW, createdAt=NOW, updatedAt=NOW, state="done", generation=1,
                    attempts=2, lastErrorCode=error,
                ))
            before_payment = dict(connection.execute(sa.select(previous.tables["PaymentAttempt"])).one()._mapping)
            before_order = dict(connection.execute(sa.select(previous.tables["Order"])).one()._mapping)
        command.upgrade(config, REVIEW_REVISION)
        command.upgrade(config, REVIEW_REVISION)
        current = sa.MetaData()
        current.reflect(bind=engine)
        job = current.tables["BackgroundJob"]
        payment = current.tables["PaymentAttempt"]
        with engine.connect() as connection:
            assert dict(connection.execute(sa.select(previous.tables["PaymentAttempt"])).one()._mapping) == before_payment
            assert dict(connection.execute(sa.select(previous.tables["Order"])).one()._mapping) == before_order
            assert connection.execute(sa.select(job.c.state).order_by(job.c.id)).scalars().all() == ["failed", "done"]
            row = connection.execute(sa.select(payment)).one()._mapping
            assert not row["disputed"] and row["observationVersion"] == 0 and row["observationState"] is None
        with pytest.raises((sa.exc.IntegrityError, sa.exc.OperationalError)) as rejected, engine.begin() as connection:
            connection.execute(job.update().where(job.c.id == 1).values(lastDurationMs=-1))
        if mysql:
            assert rejected.value.orig.args[0] == 3819  # MySQL CHECK violation, classified as OperationalError by PyMySQL.
        else:
            assert "CHECK constraint failed" in str(rejected.value.orig)
        if history == "bank":
            with engine.begin() as connection:
                connection.execute(payment.update().values(observationState="unknown", observationReason="disputed", disputed=True))
        if history == "timing":
            with engine.begin() as connection:
                connection.execute(job.update().where(job.c.id == 1).values(lastStartedAt=NOW, lastFinishedAt=NOW, lastDurationMs=125))
        if history != "unused":
            with pytest.raises(RuntimeError, match="history cannot be discarded"):
                command.downgrade(config, PREVIOUS_REVISION)
            assert "disputed" in {column["name"] for column in sa.inspect(engine).get_columns("PaymentAttempt")}
        else:
            command.downgrade(config, PREVIOUS_REVISION)
            with engine.connect() as connection:
                assert connection.execute(sa.select(previous.tables["BackgroundJob"].c.state).order_by(job.c.id)).scalars().all() == ["done", "done"]
                assert dict(connection.execute(sa.select(previous.tables["PaymentAttempt"])).one()._mapping) == before_payment
    finally:
        if mysql:
            reset()
        engine.dispose()
