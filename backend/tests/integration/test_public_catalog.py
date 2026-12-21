from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
from threading import Event as ThreadEvent, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

from factories import single_day_variant
import pytest

from services.sales.catalog import build_catalog, publish_catalog
from services.sales.config import SalesConfig

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.sale import Sale
    from data.ticket_type import TicketType
    from data.user import User
    from fixture_types import UserFactory


NOW = datetime(2026, 11, 19, 12)


@dataclass(frozen=True)
class PublicCatalogContext:
    event: Event
    sale: Sale
    variants: tuple[TicketType, ...]
    config: SalesConfig

    @property
    def path(self) -> Path:
        assert self.config.catalog_dir is not None
        return self.config.catalog_dir / f"{self.sale.publicKey}.json"


@pytest.fixture
def public_catalog_context(db_session: Session, admin: User, user_factory, tmp_path: Path) -> PublicCatalogContext:
    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale

    seller = user_factory("catalog-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Public concert", date(2026, 11, 20))
    Event.get(event.id, for_update=True, db_sess=db_session)
    variants = tuple(single_day_variant(admin, event, name, price, NOW, quantity=quantity) for name, price, quantity in (
        ("Unlimited", 100, None), ("Limited", 150, 1), ("Sold out", 200, 0),
        ("Unpublished", 300, None), ("Free", 0, None), ("No price", None, None),
    ))
    sale = Sale.configure(admin, event, seller)
    db_session.flush()
    for variant in variants:
        variant.onlineSaleEnabled = variant.name != "Unpublished"
    sale.enabled = True
    db_session.commit()
    config = SalesConfig(
        enabled=True, seller_id=seller.id, public_origin="https://example.test",
        catalog_dir=tmp_path / "public" / "catalog", private_dir=tmp_path / "private",
    )
    return PublicCatalogContext(event, sale, variants, config)


def _held_order(db_session: Session, context: PublicCatalogContext) -> int:
    from data.sales.order import Order
    from data.sales.order import OrderItem

    variant = context.variants[1]
    order = Order(
        saleId=context.sale.id, publicRef=str(uuid4()), requestId=str(uuid4()), requestHash="a" * 64,
        accessTokenHash=b"s" * 32, buyerEmail="private-buyer@example.test", total=variant.price,
        createdAt=NOW - timedelta(hours=1), expiresAt=NOW - timedelta(minutes=40), accessExpiresAt=NOW + timedelta(days=1),
    )
    db_session.add(order)
    db_session.flush()
    item = OrderItem(
        orderId=order.id, position=1, clientItemId="private-visitor", typeId=variant.id, typeName=variant.name,
        eventDate=context.event.date, dayOffsets=[0], personName="Private buyer name", personLink="private-link",
        basePrice=variant.price, discountAmount=0, finalPrice=variant.price,
    )
    db_session.add(item)
    db_session.commit()
    return order.id


def test_catalog_orders_individual_dates_before_the_pass(db_session: Session, admin: User, user_factory: UserFactory, tmp_path: Path):
    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale
    from data.ticket_category import TicketCategory
    from data.ticket_type import TicketType

    seller = user_factory("catalog-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Two days", date(2026, 11, 30), twoDays=True)
    Event.get(event.id, for_update=True, db_sess=db_session)
    category = TicketCategory.add(admin, event, "Standard", NOW)
    for name, days in (("Both", [0, 1]), ("Second", [1]), ("First", [0])):
        variant = TicketType.add(admin, event, name, 100, NOW, category, days)
        variant.onlineSaleEnabled = True
    sale = Sale.configure(admin, event, seller)
    sale.enabled = True
    db_session.commit()
    config = SalesConfig(
        enabled=True, seller_id=seller.id, public_origin="https://example.test",
        catalog_dir=tmp_path / "public" / "catalog", private_dir=tmp_path / "private",
    )
    catalog = build_catalog(sale.id, config=config, now=NOW)
    assert [item["name"] for item in catalog["ticketTypes"]] == ["First", "Second", "Both"]


def test_catalog_has_explicit_public_fields_and_all_availability_states(db_session: Session, public_catalog_context: PublicCatalogContext):
    context = public_catalog_context
    _held_order(db_session, context)
    data = build_catalog(context.sale.id, config=context.config, now=NOW)
    assert set(data) == {"schemaVersion", "catalogVersion", "generatedAt", "event", "ticketTypes", "maxTickets"}
    assert data["schemaVersion"] == 1
    assert data["maxTickets"] == context.config.max_tickets
    assert data["generatedAt"] == "2026-11-19T12:00:00Z"
    assert data["event"] == {"id": context.event.id, "name": "Public concert", "date": "2026-11-20", "endDate": "2026-11-20"}
    assert [(item["name"], item["status"]) for item in data["ticketTypes"]] == [
        ("Unlimited", "available"), ("Limited", "temporarily_reserved"), ("Sold out", "sold_out"),
    ]
    for item in data["ticketTypes"]:
        assert set(item) == {"typeId", "name", "category", "validDates", "price", "status"}
        assert item["validDates"] == ["2026-11-20"]
        assert set(item["category"]) == {"id", "name"}
    raw = json.dumps(data)
    assert "private-buyer" not in raw and "Private buyer name" not in raw and "private-link" not in raw


@pytest.mark.parametrize("switch", ["global", "sale", "seller", "deleted_event"])
def test_stopped_sale_keeps_published_types_with_closed_status(
    db_session: Session, public_catalog_context: PublicCatalogContext, switch: str,
):
    context = public_catalog_context
    config = context.config
    if switch == "global":
        config = replace(config, enabled=False)
    elif switch == "sale":
        context.sale.enabled = False
        db_session.commit()
    elif switch == "seller":
        config = replace(config, seller_id=context.config.seller_id + 1)
    else:
        context.event.deleted = True
        db_session.commit()
    data = build_catalog(context.sale.id, config=config, now=NOW)
    assert len(data["ticketTypes"]) == 3
    assert {item["status"] for item in data["ticketTypes"]} == {"sales_closed"}


def test_scanner_active_flag_does_not_close_sales(db_session: Session, public_catalog_context: PublicCatalogContext):
    context = public_catalog_context
    context.event.active = False
    db_session.commit()
    data = build_catalog(context.sale.id, config=context.config)
    assert data["ticketTypes"][0]["status"] == "available"


def test_publish_is_atomic_public_readable_and_marks_confirmed_version(db_session: Session, public_catalog_context: PublicCatalogContext):
    context = public_catalog_context
    assert publish_catalog(context.sale.id, config=context.config, now=NOW)
    data = json.loads(context.path.read_text(encoding="utf-8"))
    assert data == build_catalog(context.sale.id, config=context.config, now=NOW)
    # Reading the expired fixture before publication can establish an old MySQL
    # snapshot. End that reader transaction before observing the publisher commit.
    db_session.rollback()
    db_session.refresh(context.sale)
    assert context.sale.publishedVersion == data["catalogVersion"]
    assert not list(context.path.parent.glob("*.tmp"))
    if os.name != "nt":
        assert context.path.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("contents", [
    None,
    "{broken",
    '{"schemaVersion":1,"event":' + "[" * 1200 + "0" + "]" * 1200 + "}",
], ids=["missing", "malformed", "deeply_nested"])
def test_missing_or_corrupt_public_file_is_repaired(
    db_session: Session, public_catalog_context: PublicCatalogContext, contents: str | None,
):
    context = public_catalog_context
    assert publish_catalog(context.sale.id, config=context.config, now=NOW)
    original = json.loads(context.path.read_text(encoding="utf-8"))["catalogVersion"]
    if contents is not None:
        context.path.write_text(contents, encoding="utf-8")
    else:
        context.path.unlink()
    assert publish_catalog(context.sale.id, config=context.config, now=NOW)
    db_session.rollback()
    db_session.refresh(context.sale)
    assert context.sale.catalogVersion == original + 1
    assert json.loads(context.path.read_text(encoding="utf-8"))["catalogVersion"] == context.sale.catalogVersion
    assert publish_catalog(context.sale.id, config=context.config, now=NOW)
    assert json.loads(context.path.read_text(encoding="utf-8")) == build_catalog(context.sale.id, config=context.config, now=NOW)


def test_replace_failure_keeps_old_file_and_does_not_acknowledge_new_version(
    db_session: Session, public_catalog_context: PublicCatalogContext, monkeypatch: pytest.MonkeyPatch,
):
    from data.event import Event

    context = public_catalog_context
    assert publish_catalog(context.sale.id, config=context.config, now=NOW)
    previous = context.path.read_bytes()
    Event.get(context.event.id, for_update=True, db_sess=db_session)
    context.sale.catalogVersion += 1
    db_session.commit()

    def fail_replace(*args):
        raise OSError("Simulated full disk")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="Simulated full disk"):
            publish_catalog(context.sale.id, config=context.config)
    assert context.path.read_bytes() == previous
    assert not list(context.path.parent.glob("*.tmp"))
    db_session.refresh(context.sale)
    assert context.sale.publishedVersion == context.sale.catalogVersion - 1
    assert publish_catalog(context.sale.id, config=context.config)


@pytest.mark.parametrize("remove_new_file", [False, True])
def test_paused_old_publisher_cannot_overwrite_newer_snapshot(
    db_session: Session, public_catalog_context: PublicCatalogContext, monkeypatch: pytest.MonkeyPatch, remove_new_file: bool,
):
    from services.sales import catalog as public_catalog
    from data.event import Event

    context = public_catalog_context
    captured = ThreadEvent()
    proceed = ThreadEvent()
    original = public_catalog._build_snapshot
    old_version = context.sale.catalogVersion
    results: list[bool] = []
    errors: list[BaseException] = []

    def pause_old(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        if snapshot.data["catalogVersion"] == old_version:
            captured.set()
            if not proceed.wait(10):
                raise RuntimeError("New publisher did not finish")
        return snapshot

    def old_publisher():
        try:
            results.append(publish_catalog(context.sale.id, config=context.config))
        except BaseException as error:
            errors.append(error)

    monkeypatch.setattr(public_catalog, "_build_snapshot", pause_old)
    thread = Thread(target=old_publisher)
    thread.start()
    try:
        assert captured.wait(10)
        Event.get(context.event.id, for_update=True, db_sess=db_session)
        context.sale.catalogVersion += 1
        db_session.commit()
        assert publish_catalog(context.sale.id, config=context.config)
        newer = context.path.read_bytes()
        if remove_new_file:
            context.path.unlink()
    finally:
        proceed.set()
        thread.join(10)
    assert not thread.is_alive() and not errors
    assert results == [False]
    if remove_new_file:
        assert not context.path.exists()
        assert publish_catalog(context.sale.id, config=context.config)
    else:
        assert context.path.read_bytes() == newer


def test_overlapping_file_lock_defers_publication(public_catalog_context: PublicCatalogContext):
    from services.sales import catalog as public_catalog

    context = public_catalog_context
    path = context.config.private_dir / "catalog-locks" / f"{context.sale.publicKey}.lock"
    with public_catalog._publication_lock(path) as acquired:
        assert acquired
        assert publish_catalog(context.sale.id, config=context.config) is False
        assert not context.path.exists()
    assert publish_catalog(context.sale.id, config=context.config)


@pytest.mark.parametrize("key", ["../../escape", "a" * 31, "a" * 33, "A" * 32, "a" * 31 + "/"])
def test_unsafe_public_key_never_reaches_filesystem(
    db_session: Session, public_catalog_context: PublicCatalogContext, key: str,
):
    from sqlalchemy import update
    from sqlalchemy.exc import DataError

    from data.sales.sale import Sale

    context = public_catalog_context
    # Direct SQL models a corrupt pre-existing database rather than an ORM edit.
    statement = update(Sale).where(Sale.id == context.sale.id).values(publicKey=key)
    if db_session.get_bind().dialect.name == "mysql" and len(key) > 32:
        # Strict MySQL rejects this corruption before it can be persisted.
        with pytest.raises(DataError) as rejected:
            db_session.execute(statement)
        assert rejected.value.orig.args[0] == 1406
        db_session.rollback()
        assert not context.config.catalog_dir.exists()
        return
    db_session.execute(statement)
    db_session.commit()
    with pytest.raises(ValueError, match="public catalog key"):
        publish_catalog(context.sale.id, config=context.config)
    assert not context.config.catalog_dir.exists()
