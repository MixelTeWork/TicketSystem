from __future__ import annotations

import errno
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, TypedDict

from bafser import db_session, get_datetime_utc
from sqlalchemy import orm, select

from data._roles import Roles
from data.capacity import get_capacity_counts
from data.event import Event
from data.sale import Sale
from data.sales_config import SalesConfig, get_sales_config
from data.ticket_type import TicketType
from data.ticket_type_day import TicketTypeDay
from data.user import User
from utils.dates import as_utc_naive

CatalogStatus = Literal["available", "temporarily_reserved", "sold_out", "sales_closed"]
_PUBLIC_KEY = re.compile(r"[0-9a-f]{32}\Z")
_MAX_CATALOG_BYTES = 8 * 1024 * 1024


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


@dataclass(frozen=True)
class _CatalogSnapshot:
    sale_id: int
    event_id: int
    public_key: str
    data: PublicCatalogData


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
        sale = Sale.get(sale_id, db_sess=session)
        if sale is None or not _PUBLIC_KEY.fullmatch(sale.publicKey):
            raise ValueError("Sale has no valid public catalog key")
        event = Event.get(sale.eventId, includeDeleted=True, db_sess=session)
        if event is None:
            raise ValueError("Sale event is missing")
        seller = User.get(sale.sellerId, includeDeleted=True, db_sess=session)
        closed = (
            not config.enabled
            or not sale.enabled
            or event.deleted
            or config.seller_id != sale.sellerId
            or seller is None
            or seller.deleted
            or not seller.has_any_role((Roles.owner,))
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
        return _CatalogSnapshot(sale.id, event.id, sale.publicKey, data)


def build_catalog(sale_id: int, *, config: SalesConfig, now: datetime | None = None) -> PublicCatalogData:
    """Read one public snapshot without locks, writes, or a request-owned session."""
    return _build_snapshot(sale_id, config, get_datetime_utc() if now is None else now).data


@contextmanager
def _publication_lock(path: Path) -> Iterator[bool]:
    """Try one process-owned lock; a busy publisher leaves its durable job ready."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
                return
            try:
                yield True
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _file_version(path: Path, event_id: int) -> int | None:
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
    if not isinstance(value, dict) or value.get("schemaVersion") != 1:
        return None
    event = value.get("event")
    version = value.get("catalogVersion")
    if not isinstance(event, dict) or event.get("id") != event_id or type(version) is not int or version < 1:
        return None
    return version


def _snapshot_is_current(snapshot: _CatalogSnapshot) -> bool:
    # This fresh nonlocking read also protects recovery after someone removed a
    # newer JSON file. It does not hold a financial transaction during file IO.
    with db_session.create_session() as session:
        current = session.execute(select(Sale.catalogVersion, Sale.publicKey).where(Sale.id == snapshot.sale_id)).one_or_none()
        return current is not None and current.catalogVersion == snapshot.data["catalogVersion"] and current.publicKey == snapshot.public_key


def _write_catalog(path: Path, data: PublicCatalogData) -> None:
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(raw) > _MAX_CATALOG_BYTES:
        raise ValueError("Public catalog exceeds the supported size")
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o644)
            else:
                os.chmod(temporary, 0o644)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
        sale.publishedVersion = max(sale.publishedVersion, version)
        session.commit()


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
        if not acquired or not _snapshot_is_current(snapshot):
            return False
        existing = _file_version(path, snapshot.event_id)
        if existing is not None and existing > snapshot.data["catalogVersion"]:
            return False
        _write_catalog(path, snapshot.data)
    _mark_published(snapshot)
    return True
