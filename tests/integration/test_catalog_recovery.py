from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from threading import Event as ThreadEvent, Thread, current_thread
from typing import TYPE_CHECKING

from factories import single_day_variant
import pytest
from sqlalchemy import create_engine, delete, update
from sqlalchemy.orm import sessionmaker

from data import Roles
from data.event import Event
from services.sales.catalog import publish_catalog
from data.sales.sale import Sale
from services.sales.config import SalesConfig
from data.user import User
from services.sales.catalog import recover_catalogs
from utils.file_lock import try_file_lock

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

NOW = datetime(2026, 11, 20, 12)


@dataclass(frozen=True)
class RecoveryContext:
    sale_id: int
    event_id: int
    seller_id: int
    public_key: str
    config: SalesConfig

    @property
    def path(self) -> Path:
        assert self.config.catalog_dir is not None
        return self.config.catalog_dir / f"{self.public_key}.json"


@pytest.fixture
def recovery_context(db_session: Session, admin: User, user_factory, tmp_path: Path) -> RecoveryContext:
    seller = user_factory("recovery-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Recoverable catalog", date(2026, 12, 1))
    Event.get(event.id, for_update=True, db_sess=db_session)
    variant = single_day_variant(admin, event, "Admission", 100, NOW)
    variant.onlineSaleEnabled = True
    sale = Sale.configure(admin, event, seller)
    sale.enabled = True
    db_session.flush()
    config = SalesConfig(
        enabled=True, seller_id=seller.id, public_origin="https://example.test",
        catalog_dir=tmp_path / "public", private_dir=tmp_path / "private",
    )
    context = RecoveryContext(sale.id, event.id, seller.id, sale.publicKey, config)
    db_session.commit()
    return context


def _metadata(context: RecoveryContext) -> tuple[int, int, str | None, int | None, int, int]:
    from bafser import db_session

    from data.sales.jobs import BackgroundJob, JobKind

    with db_session.create_session() as session:
        sale = Sale.get(context.sale_id, db_sess=session)
        job = session.query(BackgroundJob).filter_by(kind=JobKind.publish_catalog, referenceId=context.sale_id).one()
        assert sale is not None
        return (
            sale.catalogVersion, sale.publishedVersion, sale.catalogFingerprint, sale.catalogFingerprintVersion,
            job.generation, job.attempts,
        )


def _read(context: RecoveryContext) -> dict:
    return json.loads(context.path.read_text(encoding="utf-8"))


def test_initial_publication_keeps_first_version_and_healthy_scan_is_idle(recovery_context: RecoveryContext):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    version, published, fingerprint, fingerprint_version, generation, _ = _metadata(context)
    assert version == published == fingerprint_version == 1
    assert fingerprint is not None and len(fingerprint) == 64
    assert recover_catalogs(config=context.config, now=NOW + timedelta(days=1)) == 0
    changed_rates = replace(context.config, quote_rate=7, payment_rate=8)
    assert recover_catalogs(config=changed_rates, now=NOW + timedelta(days=2)) == 0
    assert _metadata(context) == (version, published, fingerprint, fingerprint_version, generation, 0)


@pytest.mark.parametrize("change", ["missing", "config"])
def test_publication_and_recovery_need_only_one_database_connection(
    app: Flask, db_session: Session, recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch, change: str,
):
    from bafser import db_session as sessions

    context = recovery_context
    engine = create_engine(
        db_session.get_bind().url, pool_size=1, max_overflow=0, pool_timeout=0.15, hide_parameters=True,
    )
    if engine.dialect.name == "sqlite":
        sessions.setup_sqlite(engine)
    # Release any fixture-owned transaction before replacing the session factory.
    db_session.rollback()
    try:
        with monkeypatch.context() as patch, app.app_context():
            patch.setattr(sessions, "create_session", sessionmaker(bind=engine))
            assert publish_catalog(context.sale_id, config=context.config, now=NOW)
            assert _metadata(context)[:2] == (1, 1)
            assert recover_catalogs(config=context.config, now=NOW) == 0

            config = replace(context.config, enabled=False) if change == "config" else context.config
            if change == "missing":
                context.path.unlink()
            assert recover_catalogs(config=config, now=NOW) == 1
            pending = _metadata(context)
            assert pending[0] == pending[3] == 2 and pending[1] == 1
            assert recover_catalogs(config=config, now=NOW) == 0
            assert _metadata(context) == pending
            assert publish_catalog(context.sale_id, config=config, now=NOW)
            assert _read(context)["catalogVersion"] == 2
            expected_status = "sales_closed" if change == "config" else "available"
            assert {item["status"] for item in _read(context)["ticketTypes"]} == {expected_status}
            assert _metadata(context)[:2] == (2, 2)
            assert recover_catalogs(config=config, now=NOW) == 0
            assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("setting,value", [
    ("enabled", False), ("seller_id", 999999), ("public_origin", "https://changed.example.test"),
    ("max_tickets", 19), ("reservation_seconds", 1300), ("access_seconds", 90000),
])
def test_config_meaning_gets_one_new_version(
    recovery_context: RecoveryContext, setting: str, value: object,
):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    previous = _read(context)
    config = replace(context.config, **{setting: value})
    assert recover_catalogs(config=config, now=NOW) == 1
    assert _metadata(context)[0] == previous["catalogVersion"] + 1
    assert recover_catalogs(config=config, now=NOW) == 0
    assert publish_catalog(context.sale_id, config=config, now=NOW)
    current = _read(context)
    assert current["catalogVersion"] == previous["catalogVersion"] + 1
    if setting in ("enabled", "seller_id"):
        assert {item["status"] for item in current["ticketTypes"]} == {"sales_closed"}


@pytest.mark.parametrize("change", ["deleted", "role"])
def test_unmanaged_seller_change_closes_catalog_under_new_version(
    db_session: Session, recovery_context: RecoveryContext, change: str,
):
    from bafser import UserRole

    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    if change == "deleted":
        db_session.execute(update(User).where(User.id == context.seller_id).values(deleted=True))
    else:
        db_session.execute(delete(UserRole).where(UserRole.userId == context.seller_id, UserRole.roleId == Roles.owner))
    db_session.commit()
    assert recover_catalogs(config=context.config, now=NOW) == 1
    assert recover_catalogs(config=context.config, now=NOW) == 0
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert _read(context)["catalogVersion"] == 2
    assert {item["status"] for item in _read(context)["ticketTypes"]} == {"sales_closed"}


@pytest.mark.parametrize("damage", ["missing", "corrupt", "invalid_timestamp", "different_meaning"])
def test_cache_loss_or_different_same_version_content_reserves_one_target(recovery_context: RecoveryContext, damage: str):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    if damage == "missing":
        context.path.unlink()
    elif damage == "corrupt":
        context.path.write_text("{broken", encoding="utf-8")
    else:
        previous = _read(context)
        if damage == "invalid_timestamp":
            previous["generatedAt"] = "invalid"
        else:
            previous["ticketTypes"][0]["price"] = 999
        context.path.write_text(json.dumps(previous), encoding="utf-8")
    assert recover_catalogs(config=context.config, now=NOW) == 1
    target = _metadata(context)
    assert target[0] == target[3] == 2 and target[1] == 1
    assert recover_catalogs(config=context.config, now=NOW) == 0
    assert _metadata(context) == target
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert _read(context)["catalogVersion"] == 2 and _read(context)["ticketTypes"][0]["price"] == 100
    assert _metadata(context)[1] == 2


def test_publisher_cannot_publish_config_change_before_scan_under_old_version(recovery_context: RecoveryContext):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert publish_catalog(context.sale_id, config=replace(context.config, enabled=False), now=NOW)
    assert _read(context)["catalogVersion"] == 2
    assert {item["status"] for item in _read(context)["ticketTypes"]} == {"sales_closed"}


def test_first_publication_failure_keeps_its_initial_pending_target(
    recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch,
):
    context = recovery_context

    def fail_write(*args, **kwargs):
        raise OSError("disposable first publication failure")

    with monkeypatch.context() as patch:
        patch.setattr("services.sales.catalog._write_catalog", fail_write)
        for _ in range(2):
            with pytest.raises(OSError, match="first publication failure"):
                publish_catalog(context.sale_id, config=context.config, now=NOW)
            assert _metadata(context)[:2] == (1, 0)
            assert recover_catalogs(config=context.config, now=NOW) == 0
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert _read(context)["catalogVersion"] == 1


@pytest.mark.parametrize("damage", ["missing", "corrupt", "config"])
def test_repeated_filesystem_failure_reuses_durable_version_and_queue_generation(
    recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch, damage: str,
):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    config = replace(context.config, enabled=False) if damage == "config" else context.config
    if damage == "missing":
        context.path.unlink()
    elif damage == "corrupt":
        context.path.write_text("invalid", encoding="utf-8")
    assert recover_catalogs(config=config, now=NOW) == 1
    pending = _metadata(context)

    def fail_write(*args, **kwargs):
        raise OSError("disposable test filesystem unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("services.sales.catalog._write_catalog", fail_write)
        for _ in range(3):
            with pytest.raises(OSError, match="disposable test"):
                publish_catalog(context.sale_id, config=config, now=NOW)
            assert recover_catalogs(config=config, now=NOW) == 0
            assert _metadata(context) == pending
    assert publish_catalog(context.sale_id, config=config, now=NOW)
    assert _read(context)["catalogVersion"] == pending[0]


def test_unchanged_pending_target_does_not_revive_exhausted_publication_job(
    db_session: Session, recovery_context: RecoveryContext,
):
    from data.sales.jobs import BackgroundJob, JobKind, JobState

    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    context.path.unlink()
    assert recover_catalogs(config=context.config, now=NOW) == 1
    db_session.execute(update(BackgroundJob).where(
        BackgroundJob.kind == JobKind.publish_catalog, BackgroundJob.referenceId == context.sale_id,
    ).values(state=JobState.failed, attempts=5, lastErrorCode="catalog_unavailable"))
    db_session.commit()
    exhausted = _metadata(context)
    assert exhausted[-1] == 5
    assert recover_catalogs(config=context.config, now=NOW) == 0
    assert _metadata(context) == exhausted
    job = db_session.query(BackgroundJob).filter_by(kind=JobKind.publish_catalog, referenceId=context.sale_id).one()
    assert job.state == JobState.failed and job.lastErrorCode == "catalog_unavailable"


@pytest.mark.parametrize("change_meaning", [False, True])
def test_written_file_without_db_ack_requires_matching_durable_meaning(
    recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch, change_meaning: bool,
):
    context = recovery_context

    def lost_ack(*args, **kwargs):
        raise RuntimeError("disposable acknowledgement loss")

    with monkeypatch.context() as patch:
        patch.setattr("services.sales.catalog._mark_published", lost_ack)
        with pytest.raises(RuntimeError, match="acknowledgement loss"):
            publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert _read(context)["catalogVersion"] == 1
    assert _metadata(context)[:2] == (1, 0)
    config = replace(context.config, enabled=False) if change_meaning else context.config
    assert recover_catalogs(config=config, now=NOW) == 1
    target = 2 if change_meaning else 1
    assert _metadata(context)[0] == target
    if not change_meaning:
        assert _metadata(context)[1] == 1
    assert publish_catalog(context.sale_id, config=config, now=NOW)
    assert _read(context)["catalogVersion"] == target
    assert recover_catalogs(config=config, now=NOW) == 0


def test_restored_database_does_not_adopt_file_without_saved_meaning(db_session: Session, recovery_context: RecoveryContext):
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    db_session.execute(update(Sale).where(Sale.id == context.sale_id).values(
        publishedVersion=0, catalogFingerprint=None, catalogFingerprintVersion=None,
    ))
    db_session.commit()
    # A reservation deadline is part of the offer even when the JSON looks identical.
    config = replace(context.config, reservation_seconds=context.config.reservation_seconds + 60)
    assert recover_catalogs(config=config, now=NOW) == 1
    assert _metadata(context)[:2] == (2, 0)
    assert publish_catalog(context.sale_id, config=config, now=NOW)
    assert _read(context)["catalogVersion"] == 2
    assert recover_catalogs(config=config, now=NOW) == 0


def test_bounded_cursor_reaches_later_sales(
    db_session: Session, admin: User, recovery_context: RecoveryContext,
):
    context = recovery_context
    assert context.config.catalog_dir is not None
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    later: list[tuple[int, Path]] = []
    for index in range(2):
        event = Event.new(admin, f"Later catalog {index}", date(2026, 12, 1))
        Event.get(event.id, for_update=True, db_sess=db_session)
        seller = User.get(context.seller_id, db_sess=db_session)
        assert seller is not None
        sale = Sale.configure(admin, event, seller)
        db_session.flush()
        later.append((sale.id, context.config.catalog_dir / f"{sale.publicKey}.json"))
        db_session.commit()
    db_session.rollback()
    for sale_id, _ in later:
        assert publish_catalog(sale_id, config=context.config, now=NOW)
    later[-1][1].unlink()
    assert [recover_catalogs(config=context.config, limit=1, now=NOW) for _ in range(3)] == [0, 0, 1]
    assert publish_catalog(later[-1][0], config=context.config, now=NOW)
    assert json.loads(later[-1][1].read_text(encoding="utf-8"))["catalogVersion"] == 2


def test_busy_recovery_process_does_not_wait_or_touch_sales(recovery_context: RecoveryContext):
    context = recovery_context
    assert context.config.private_dir is not None
    with try_file_lock(context.config.private_dir / "catalog-recovery" / "scan.lock") as acquired:
        assert acquired
        assert recover_catalogs(config=context.config, now=NOW) == 0
    assert recover_catalogs(config=context.config, now=NOW) == 1
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)


def test_catalog_io_runs_without_database_connections(recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch):
    from bafser import db_session

    from services.sales import catalog as public_catalog
    from services.sales import catalog as catalog_recovery

    context = recovery_context
    engine = db_session.get_engine()
    baseline = engine.pool.checkedout()
    read_catalog, write_catalog, write_cursor = public_catalog._read_catalog, public_catalog._write_catalog, catalog_recovery._write_cursor
    checks: list[str] = []

    def read(*args, **kwargs):
        assert engine.pool.checkedout() == baseline
        checks.append("read")
        return read_catalog(*args, **kwargs)

    def write(*args, **kwargs):
        assert engine.pool.checkedout() == baseline
        checks.append("write")
        return write_catalog(*args, **kwargs)

    def cursor(*args, **kwargs):
        assert engine.pool.checkedout() == baseline
        checks.append("cursor")
        return write_cursor(*args, **kwargs)

    monkeypatch.setattr(public_catalog, "_read_catalog", read)
    monkeypatch.setattr(catalog_recovery, "_read_catalog", read)
    monkeypatch.setattr(public_catalog, "_write_catalog", write)
    monkeypatch.setattr(catalog_recovery, "_write_cursor", cursor)
    assert recover_catalogs(config=context.config, now=NOW) == 1
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert set(checks) == {"read", "write", "cursor"}


@pytest.mark.mysql
def test_recovery_reads_seller_roles_after_event_lock_wait(
    app: Flask, recovery_context: RecoveryContext, monkeypatch: pytest.MonkeyPatch,
):
    from bafser import UserRole, db_session

    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires MySQL Event row locking")
    context = recovery_context
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    waiting = ThreadEvent()
    original_get = Event.get
    results: list[int] = []
    errors: list[BaseException] = []

    def get_event(*args, **kwargs):
        if current_thread().name == "catalog-recovery-wait" and kwargs.get("for_update"):
            waiting.set()
        return original_get(*args, **kwargs)

    def recover():
        try:
            results.append(recover_catalogs(config=context.config, now=NOW))
        except BaseException as error:
            errors.append(error)

    with db_session.create_session() as blocker:
        Event.get(context.event_id, for_update=True, db_sess=blocker)
        monkeypatch.setattr(Event, "get", get_event)
        thread = Thread(target=recover, name="catalog-recovery-wait")
        thread.start()
        try:
            assert waiting.wait(10)
            with db_session.create_session() as writer:
                writer.execute(delete(UserRole).where(UserRole.userId == context.seller_id, UserRole.roleId == Roles.owner))
                writer.commit()
        finally:
            blocker.commit()
            thread.join(10)
    assert not thread.is_alive() and not errors and results == [1]
    assert _metadata(context)[0] == 2
    assert publish_catalog(context.sale_id, config=context.config, now=NOW)
    assert {item["status"] for item in _read(context)["ticketTypes"]} == {"sales_closed"}
