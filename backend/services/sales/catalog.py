from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, TypedDict, cast

from bafser import atomic_write, db_session, get_datetime_utc
from flask import has_app_context
from sqlalchemy import event as sa_event
from sqlalchemy import orm, select
from sqlalchemy.orm import Session, SessionTransaction

from data import Roles
from data.event import Event
from data.sales.jobs import BackgroundJob, JobKind
from data.sales.sale import Sale
from data.ticket_type import TicketType
from data.ticket_type_day import TicketTypeDay
from data.user import User
from services.sales.capacity import get_capacity_counts
from services.sales.config import SalesConfig, get_sales_config
from utils.dates import as_utc_naive
from utils.file_lock import try_file_lock
from utils.file_lock import try_file_lock as _publication_lock

CatalogStatus = Literal["available", "temporarily_reserved", "sold_out", "sales_closed"]
_PUBLIC_KEY = re.compile(r"[0-9a-f]{32}\Z")
_MAX_CATALOG_BYTES = 8 * 1024 * 1024
_MAX_CURSOR_BYTES = 128
_PENDING = "ticketsystem.catalog_pending"
_COMMITTED = "ticketsystem.catalog_committed"


class PublicCategoryData(TypedDict):
    id: int
    name: str


class PublicTicketTypeData(TypedDict):
    typeId: int
    name: str
    category: PublicCategoryData
    validDates: list[str]
    price: int
    status: CatalogStatus


class PublicEventData(TypedDict):
    id: int
    name: str
    date: str
    endDate: str


class PublicCatalogData(TypedDict):
    schemaVersion: Literal[1]
    catalogVersion: int
    generatedAt: str
    event: PublicEventData
    ticketTypes: list[PublicTicketTypeData]


def build_catalog(sale_id: int, *, config: SalesConfig, now: datetime | None = None) -> PublicCatalogData:
    """Read one public snapshot without locks, writes, or a request-owned session."""
    return _build_snapshot(sale_id, config, get_datetime_utc() if now is None else now).data


def publish_catalog(sale_id: int, *, config: SalesConfig | None = None, now: datetime | None = None) -> bool:
    """Publish atomically after commit; false means busy/stale and remains retryable.

    Filesystem/DB errors propagate to the caller without rolling back the earlier
    order transaction. The durable queue owns acknowledgement and later recovery.
    """
    config = get_sales_config() if config is None else config
    if config.catalog_dir is None or config.private_dir is None:
        raise ValueError("Catalog publication directories are not configured")
    snapshot = _build_snapshot(sale_id, config, get_datetime_utc() if now is None else now)
    path = config.catalog_dir / f"{snapshot.public_key}.json"
    lock_path = config.private_dir / "catalog-locks" / f"{snapshot.public_key}.lock"
    with _publication_lock(lock_path) as acquired:
        if not acquired:
            return False
        existing = _read_catalog(path, snapshot.event_id)
        prepared = _prepare_catalog(snapshot, config, existing, now)
        if prepared is None or not _snapshot_is_current(prepared.snapshot, config):
            return False
        snapshot = prepared.snapshot
        if prepared.needs_publication:
            _write_catalog(path, snapshot.data)
    _mark_published(snapshot)
    return True


def recover_catalogs(*, config: SalesConfig, limit: int = 100, now: datetime | None = None) -> int:
    """Stage bounded catalog repairs, returning the number of changed Sale intents.

    The publication queue owns filesystem retries and failure limits. A persisted
    ring cursor prevents healthy low IDs from starving later sales. Deployment
    must stop old writers and use one active SalesConfig for this private store.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("Invalid catalog recovery limit")
    if config.catalog_dir is None or config.private_dir is None:
        return 0
    directory = config.private_dir / "catalog-recovery"
    cursor_path = directory / "cursor.json"
    touched = 0
    with try_file_lock(directory / "scan.lock") as acquired:
        if not acquired:
            return 0
        for sale_id in _candidate_ids(_read_cursor(cursor_path), limit):
            try:
                snapshot = _build_snapshot(sale_id, config, get_datetime_utc() if now is None else now)
                path = config.catalog_dir / f"{snapshot.public_key}.json"
                with try_file_lock(config.private_dir / "catalog-locks" / f"{snapshot.public_key}.lock") as publication_acquired:
                    if publication_acquired:
                        existing = _read_catalog(path, snapshot.event_id)
                        prepared = _prepare_catalog(snapshot, config, existing, now)
                        touched += prepared is not None and prepared.touched
            except Exception:
                # Keep scanning independent sales and leave existing durable
                # targets/jobs intact. Do not expose paths or database contents.
                logging.error("catalog_recovery_failed sale_id=%s", sale_id)
            _write_cursor(cursor_path, sale_id)
    return touched


def queue_catalog_update(event: Event, *, now: datetime | None = None) -> None:
    """Change the version and persist its publication signal in the writer's transaction."""
    event.require_for_update()
    session = event.db_sess
    sale = Sale.query(for_update=True, db_sess=session).filter_by(eventId=event.id).first()
    if sale is None:
        return
    sale.catalogVersion += 1
    BackgroundJob.enqueue(JobKind.publish_catalog, sale.id, now=as_utc_naive(now or get_datetime_utc()), db_sess=session)
    _publish_after_commit(sale)


def queue_initial_catalog(sale: Sale, *, now: datetime | None = None) -> None:
    """Publish a new/idempotently configured sale without changing its initial version."""
    sale.db_sess.flush()
    BackgroundJob.enqueue(JobKind.publish_catalog, sale.id, now=as_utc_naive(now or get_datetime_utc()), db_sess=sale.db_sess)
    _publish_after_commit(sale)


@dataclass(frozen=True)
class _CatalogSnapshot:
    sale_id: int
    event_id: int
    public_key: str
    data: PublicCatalogData
    fingerprint: str


@dataclass(frozen=True)
class _CatalogPreparation:
    snapshot: _CatalogSnapshot
    needs_publication: bool
    touched: bool


def _public_meaning(data: PublicCatalogData) -> dict[str, object]:
    return {key: value for key, value in data.items() if key not in ("catalogVersion", "generatedAt")}


def _meaning_hash(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _catalog_fingerprint(data: PublicCatalogData, config: SalesConfig) -> str:
    # Paths, clocks, rate counters and credentials do not change a public offer.
    return _meaning_hash(
        {
            "catalog": _public_meaning(data),
            "config": {
                "enabled": config.enabled,
                "seller_id": config.seller_id,
                "public_origin": config.public_origin,
                "max_tickets": config.max_tickets,
                "reservation_seconds": config.reservation_seconds,
                "access_seconds": config.access_seconds,
            },
        }
    )


def _file_matches(data: PublicCatalogData | None, snapshot: _CatalogSnapshot) -> bool:
    return (
        data is not None
        and data["catalogVersion"] == snapshot.data["catalogVersion"]
        and _meaning_hash(_public_meaning(data)) == _meaning_hash(_public_meaning(snapshot.data))
    )


def _build_snapshot(sale_id: int, config: SalesConfig, now: datetime) -> _CatalogSnapshot:
    if type(sale_id) is not int or sale_id < 1:
        raise ValueError("Invalid sale ID")
    # Start a new consistent read instead of using a request's old identity map.
    # MySQL's repeatable-read snapshot covers the version and all its contents.
    with db_session.create_session() as session:
        if session.get_bind().dialect.name == "mysql":
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif session.get_bind().dialect.name == "sqlite":
            # Python 3.10 sqlite legacy transaction mode does not begin on SELECT.
            session.connection().exec_driver_sql("BEGIN")
        return _read_snapshot(sale_id, config, now, session=session)


def _read_snapshot(sale_id: int, config: SalesConfig, now: datetime, *, session: orm.Session) -> _CatalogSnapshot:
    sale = Sale.get(sale_id, db_sess=session)
    if sale is None or not _PUBLIC_KEY.fullmatch(sale.publicKey):
        raise ValueError("Sale has no valid public catalog key")
    event = Event.get(sale.eventId, includeDeleted=True, db_sess=session)
    if event is None:
        raise ValueError("Sale event is missing")
    seller = User.get(sale.sellerId, includeDeleted=True, db_sess=session)
    closed = (
        not config.configured
        or not config.enabled
        or not sale.enabled
        or event.deleted
        or config.seller_id != sale.sellerId
        or seller is None
        or seller.deleted
        or not seller.has_any_role((Roles.manager, Roles.owner))
    )
    variants = (
        TicketType.query(db_sess=session)
        .filter_by(eventId=event.id, onlineSaleEnabled=True)
        .options(
            orm.joinedload(TicketType.category),
            orm.joinedload(TicketType.event),
            orm.selectinload(TicketType.days).joinedload(TicketTypeDay.day),
        )
        .order_by(TicketType.number, TicketType.id)
        .all()
    )
    variants = [
        variant
        for variant in variants
        if not variant.category.deleted and variant.days_fit_period and variant.price is not None and variant.price > 0
    ]
    counts = get_capacity_counts(event, [variant.id for variant in variants], current=False)
    ticket_types: list[PublicTicketTypeData] = []
    for variant in variants:
        capacity = counts[variant.id]
        status: CatalogStatus = "available"
        if closed:
            status = "sales_closed"
        elif variant.quantity is not None and capacity.issued >= variant.quantity:
            status = "sold_out"
        elif capacity.remaining == 0:
            status = "temporarily_reserved"
        # The explicit DTO excludes designs, quotas, buyer data and provider IDs.
        assert variant.price is not None
        ticket_types.append(
            {
                "typeId": variant.id,
                "name": variant.name,
                "category": {"id": variant.category.id, "name": variant.category.name},
                "validDates": [(event.date + timedelta(days=offset)).isoformat() for offset in variant.day_offsets],
                "price": variant.price,
                "status": status,
            }
        )
    data: PublicCatalogData = {
        "schemaVersion": 1,
        "catalogVersion": sale.catalogVersion,
        "generatedAt": as_utc_naive(now).isoformat(timespec="seconds") + "Z",
        "event": {"id": event.id, "name": event.name, "date": event.date.isoformat(), "endDate": event.endDate.isoformat()},
        "ticketTypes": ticket_types,
    }
    return _CatalogSnapshot(sale.id, event.id, sale.publicKey, data, _catalog_fingerprint(data, config))


def _read_catalog(path: Path, event_id: int) -> PublicCatalogData | None:
    # A broken or missing file must be repairable. Never follow a public symlink.
    if path.is_symlink():
        return None
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CATALOG_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > _MAX_CATALOG_BYTES:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(value, dict) or type(value.get("schemaVersion")) is not int or value.get("schemaVersion") != 1:
        return None
    generated_at = value.get("generatedAt")
    if not isinstance(generated_at, str) or len(generated_at) != 20 or not generated_at.endswith("Z"):
        return None
    try:
        if datetime.fromisoformat(generated_at[:-1]).isoformat(timespec="seconds") + "Z" != generated_at:
            return None
    except ValueError:
        return None
    event = value.get("event")
    version = value.get("catalogVersion")
    if not isinstance(event, dict) or type(event.get("id")) is not int or event.get("id") != event_id or type(version) is not int or version < 1:
        return None
    try:
        _meaning_hash(_public_meaning(cast(PublicCatalogData, value)))
    except (ValueError, RecursionError):
        return None
    return cast(PublicCatalogData, value)


def _file_version(path: Path, event_id: int) -> int | None:
    value = _read_catalog(path, event_id)
    return None if value is None else value["catalogVersion"]


def _snapshot_is_current(snapshot: _CatalogSnapshot, config: SalesConfig) -> bool:
    # This fresh nonlocking read also protects recovery after someone removed a
    # newer JSON file. It does not hold a financial transaction during file IO.
    with db_session.create_session() as session:
        current = session.execute(
            select(
                Sale.catalogVersion,
                Sale.publicKey,
                Sale.catalogFingerprint,
                Sale.catalogFingerprintVersion,
            ).where(Sale.id == snapshot.sale_id)
        ).one_or_none()
        if (
            current is None
            or current.catalogVersion != snapshot.data["catalogVersion"]
            or current.publicKey != snapshot.public_key
            or current.catalogFingerprintVersion != current.catalogVersion
            or current.catalogFingerprint != snapshot.fingerprint
        ):
            return False
    # Role changes do not acquire Event or emit a managed catalog signal.
    fresh = _build_snapshot(snapshot.sale_id, config, get_datetime_utc())
    return (
        fresh.data["catalogVersion"] == snapshot.data["catalogVersion"]
        and fresh.public_key == snapshot.public_key
        and fresh.fingerprint == snapshot.fingerprint
    )


def _prepare_catalog(
    snapshot: _CatalogSnapshot,
    config: SalesConfig,
    existing: PublicCatalogData | None,
    now: datetime | None,
) -> _CatalogPreparation | None:
    """Commit one durable target before any file write; retry only DB work."""
    from services.sales.orders import retry_sales_transaction

    def prepare(session: orm.Session) -> _CatalogPreparation | None:
        if session.get_bind().dialect.name == "mysql":
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN")
        # The immutable identity lets Event be our first read. Locking reads do
        # not establish MySQL's RR snapshot before a possible Event lock wait.
        event = Event.get(snapshot.event_id, includeDeleted=True, for_update=True, db_sess=session)
        sale = Sale.get(snapshot.sale_id, for_update=True, db_sess=session)
        if (
            event is None
            or sale is None
            or sale.eventId != event.id
            or sale.publicKey != snapshot.public_key
            or sale.catalogVersion != snapshot.data["catalogVersion"]
        ):
            return None
        fresh = _read_snapshot(sale.id, config, get_datetime_utc() if now is None else now, session=session)
        if fresh.data["catalogVersion"] != sale.catalogVersion or fresh.public_key != sale.publicKey:
            return None
        version = sale.catalogVersion
        if existing is not None and existing["catalogVersion"] > version:
            return None
        proof_current = sale.catalogFingerprintVersion == version and sale.catalogFingerprint is not None
        different_meaning = proof_current and sale.catalogFingerprint != fresh.fingerprint
        different_file = existing is not None and existing["catalogVersion"] == version and not _file_matches(existing, fresh)
        # A pre-migration publication has no proof of its deployment settings.
        # Bootstrap it conservatively once rather than reusing an unknown offer.
        unproven_publication = sale.catalogFingerprintVersion is None and (sale.publishedVersion > 0 or existing is not None)
        lost_file = existing is None and sale.publishedVersion == version
        new_version = different_meaning or different_file or unproven_publication or lost_file
        touched = new_version or not proof_current
        if new_version:
            sale.catalogVersion += 1
            fresh = replace(fresh, data={**fresh.data, "catalogVersion": sale.catalogVersion})
        sale.catalogFingerprint = fresh.fingerprint
        sale.catalogFingerprintVersion = sale.catalogVersion
        matches = _file_matches(existing, fresh)
        if matches and sale.publishedVersion < sale.catalogVersion:
            # File replace may have committed while its DB acknowledgement did
            # not. Version plus the durable meaning proof makes this safe.
            sale.publishedVersion = sale.catalogVersion
            touched = True
        if not matches:
            job = session.execute(
                select(BackgroundJob.id).where(
                    BackgroundJob.kind == JobKind.publish_catalog,
                    BackgroundJob.referenceId == sale.id,
                )
            ).first()
            if new_version or job is None:
                BackgroundJob.enqueue(
                    JobKind.publish_catalog,
                    sale.id,
                    now=as_utc_naive(get_datetime_utc() if now is None else now),
                    db_sess=session,
                )
                touched = True
        return _CatalogPreparation(fresh, not matches, touched)

    return retry_sales_transaction(prepare)


def _write_catalog(path: Path, data: PublicCatalogData) -> None:
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw) > _MAX_CATALOG_BYTES:
        raise ValueError("Public catalog exceeds the supported size")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    atomic_write(path, raw, mode=0o644)


def _mark_published(snapshot: _CatalogSnapshot) -> None:
    with db_session.create_session() as session:
        event = Event.get(snapshot.event_id, includeDeleted=True, for_update=True, db_sess=session)
        if event is None:
            raise ValueError("Published catalog event is missing")
        sale = Sale.get(snapshot.sale_id, for_update=True, db_sess=session)
        if sale is None or sale.publicKey != snapshot.public_key:
            raise ValueError("Published catalog sale is missing")
        version = snapshot.data["catalogVersion"]
        if version > sale.catalogVersion:
            raise ValueError("Published catalog is ahead of its database")
        if version == sale.catalogVersion and (sale.catalogFingerprintVersion != version or sale.catalogFingerprint != snapshot.fingerprint):
            raise ValueError("Published catalog does not match its durable meaning")
        sale.publishedVersion = max(sale.publishedVersion, version)
        session.commit()


def _read_cursor(path: Path) -> int:
    if path.is_symlink():
        return 0
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CURSOR_BYTES + 1)
    except FileNotFoundError:
        return 0
    if len(raw) > _MAX_CURSOR_BYTES:
        return 0
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return 0
    return value if type(value) is int and value >= 0 else 0


def _write_cursor(path: Path, identifier: int) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".catalog-recovery-", suffix=".tmp", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(f"{identifier}\n".encode("ascii"))
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            else:
                os.chmod(temporary, 0o600)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _candidate_ids(cursor: int, limit: int) -> list[int]:
    with db_session.create_session() as session:
        identifiers = list(session.execute(select(Sale.id).where(Sale.id > cursor).order_by(Sale.id).limit(limit)).scalars())
        if len(identifiers) < limit and cursor:
            identifiers.extend(
                session.execute(
                    select(Sale.id).where(Sale.id <= cursor).order_by(Sale.id).limit(limit - len(identifiers)),
                ).scalars()
            )
        return identifiers


def _publish_after_commit(sale: Sale) -> None:
    session = sale.db_sess
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        raise ValueError("Catalog update requires an active transaction")
    pending: dict[SessionTransaction, set[int]] = session.info.setdefault(_PENDING, {})
    pending.setdefault(transaction, set()).add(sale.id)


@sa_event.listens_for(Session, "after_commit")
def _catalog_committed(session: Session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    pending: dict[SessionTransaction, set[int]] = session.info.get(_PENDING, {})
    identifiers = pending.pop(transaction, set())
    if not identifiers:
        return
    if transaction.parent is not None:
        pending.setdefault(transaction.parent, set()).update(identifiers)
    else:
        session.info.setdefault(_COMMITTED, set()).update(identifiers)


@sa_event.listens_for(Session, "after_transaction_end")
def _catalog_transaction_ended(session: Session, transaction: SessionTransaction) -> None:
    pending: dict[SessionTransaction, set[int]] = session.info.get(_PENDING, {})
    pending.pop(transaction, None)
    if not pending:
        session.info.pop(_PENDING, None)
    if transaction.parent is not None:
        return
    identifiers: set[int] = session.info.pop(_COMMITTED, set())
    if not identifiers or not has_app_context():
        return

    config = get_sales_config()
    if config.catalog_dir is None or config.private_dir is None:
        return
    # The connection is already returned to the pool. A fresh publisher must not
    # wait for a connection still held by this same request's commit callback.
    for sale_id in sorted(identifiers):
        try:
            publish_catalog(sale_id, config=config)
        except Exception:
            # Publication is best effort here; the transactionally stored job remains.
            logging.exception("catalog_publish_failed sale_id=%s", sale_id)
