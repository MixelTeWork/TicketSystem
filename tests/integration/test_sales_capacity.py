from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask import Flask
    from flask.testing import FlaskClient
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.order import Order
    from data.sales.sale import Sale
    from data.ticket_type import TicketType
    from data.user import User


NOW = datetime(2026, 11, 19, 12)


@dataclass(frozen=True)
class CapacityCatalog:
    event: Event
    first: TicketType
    second: TicketType
    sale: Sale


@pytest.fixture
def capacity_catalog(db_session: Session, admin: User, user_factory: Callable[..., User]) -> CapacityCatalog:
    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale
    from data.ticket_category import TicketCategory
    from data.ticket_type import TicketType

    seller = user_factory("capacity-owner", "Seller", Roles.owner)
    event = Event.new(admin, "Capacity", date(2026, 11, 20), twoDays=True)
    Event.get(event.id, for_update=True, db_sess=db_session)
    first_category = TicketCategory.add(admin, event, "First category", NOW)
    second_category = TicketCategory.add(admin, event, "Second category", NOW)
    first = TicketType.add(admin, event, "First day", 100, NOW, first_category, [0], 2)
    second = TicketType.add(admin, event, "Second day", 100, NOW, second_category, [1], None)
    sale = Sale.configure(admin, event, seller)
    db_session.commit()
    return CapacityCatalog(event, first, second, sale)


def hold(db_session: Session, catalog: CapacityCatalog, variant: TicketType, *, state: str = "held", paid: bool = False) -> Order:
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.states import ReservationState

    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    order = Order(
        saleId=catalog.sale.id, publicRef=str(uuid4()), requestId=str(uuid4()), requestHash="1" * 64,
        accessTokenHash=b"2" * 32, buyerEmail="buyer@example.test", total=100,
        createdAt=NOW - timedelta(days=1), expiresAt=NOW - timedelta(hours=23), accessExpiresAt=NOW + timedelta(days=1),
        reservationState=ReservationState(state), paidAt=NOW if paid else None,
    )
    db_session.add(order)
    db_session.flush()
    item = OrderItem(
        orderId=order.id, position=1, clientItemId="visitor", typeId=variant.id, typeName=variant.name,
        eventDate=catalog.event.date, dayOffsets=variant.day_offsets, personName="Visitor", personLink="",
        basePrice=100, discountAmount=0, finalPrice=100,
    )
    db_session.add(item)
    db_session.commit()
    return order


@pytest.mark.parametrize("paid", [False, True])
def test_all_held_places_count_even_after_deadline_and_when_paid(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog, paid: bool,
):
    from services.sales.capacity import CapacityCounts, get_capacity_counts
    from data.event import Event
    from data.ticket import Ticket

    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first, paid=paid)
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    Ticket.new(admin, catalog.first, catalog.event, "Manual", "", "", "CAPACITY", 100)
    counts = get_capacity_counts(catalog.event, [catalog.first.id, catalog.second.id])
    assert counts[catalog.first.id] == CapacityCounts(issued=1, reserved=1, remaining=0)
    assert counts[catalog.second.id] == CapacityCounts(issued=0, reserved=0, remaining=None)
    stats = {row["typeId"]: row for row in Ticket.stats_for_event(catalog.event.id, db_sess=db_session)}
    assert (stats[catalog.first.id]["quantity"], stats[catalog.first.id]["remaining"]) == (2, 0)
    assert (stats[catalog.second.id]["quantity"], stats[catalog.second.id]["remaining"]) == (None, None)


@pytest.mark.parametrize("state", ["released", "consumed"])
def test_released_and_consumed_holds_do_not_consume_places_twice(
    db_session: Session, capacity_catalog: CapacityCatalog, state: str,
):
    from services.sales.capacity import get_capacity_counts
    from data.event import Event

    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first, state=state)
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    assert get_capacity_counts(catalog.event, [catalog.first.id])[catalog.first.id].reserved == 0


def test_capacity_current_read_requires_event_lock_but_catalog_snapshot_does_not(
    db_session: Session, capacity_catalog: CapacityCatalog,
):
    from bafser import ForUpdateRequiredError

    from services.sales.capacity import get_capacity_counts

    catalog = capacity_catalog
    with pytest.raises(ForUpdateRequiredError):
        get_capacity_counts(catalog.event, [catalog.first.id])
    assert get_capacity_counts(catalog.event, [catalog.first.id], current=False)[catalog.first.id].remaining == 2
    assert get_capacity_counts(catalog.event, [], current=False) == {}


@pytest.mark.parametrize("operation", ["event_delete", "date_shift"])
def test_held_promises_reject_affected_destructive_changes(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog, operation: str,
):
    from services.sales.capacity import ActiveReservationsError

    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first)
    version = catalog.sale.catalogVersion
    with pytest.raises(ActiveReservationsError):
        if operation == "event_delete":
            catalog.event.delete(admin, commit=False)
        else:
            catalog.event.update(admin, "Changed", catalog.event.date + timedelta(days=1), commit=False)
    db_session.rollback()
    assert not catalog.event.deleted and not catalog.first.deleted and not catalog.first.category.deleted
    assert catalog.event.name == "Capacity"
    assert catalog.sale.catalogVersion == version


@pytest.mark.parametrize("archive", ["type", "category"])
def test_archived_catalog_preserves_existing_hold_and_http_replay_but_prevents_new_purchase(
    app: Flask, db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
    logged_in_admin: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path,
    archive: str,
):
    from services.sales.capacity import get_capacity_counts
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from services.sales.config import SalesConfig
    from data.sales.states import ReservationState

    catalog = capacity_catalog
    origin = "https://tickets.example.test"
    config = SalesConfig(
        enabled=True, seller_id=catalog.sale.sellerId, public_origin=origin,
        catalog_dir=tmp_path / "public", private_dir=tmp_path / "private",
    )
    monkeypatch.setitem(app.config, "SALES_CONFIG", config)
    with app.app_context():
        catalog.first.update(admin, catalog.first.name, 100, onlineSaleEnabled=True, commit=False)
        catalog.sale.enabled = True
        db_session.commit()
    cart = {"buyerEmail": "buyer@example.test", "items": [{"clientItemId": "one", "typeId": catalog.first.id, "personName": "Visitor"}]}
    prefix = f"/api/public/sales/v1/{catalog.sale.publicKey}"
    headers = {"Origin": origin}
    quote = logged_in_admin.post(prefix + "/quotes", json=cart, headers=headers)
    assert quote.status_code == 200, quote.get_json()
    intent = {**cart, "requestId": str(uuid4()), "accessToken": "a" * 64, "quoteHash": quote.get_json()["quoteHash"]}
    created = logged_in_admin.post(prefix + "/orders", json=intent, headers=headers)
    assert created.status_code == 201, created.get_json()
    changes = {
        "categoryChanges": [{"action": "delete", "id": catalog.first.categoryId}] if archive == "category" else [],
        "typeChanges": [{"action": "delete", "id": catalog.first.id}] if archive == "type" else [],
    }
    archived = logged_in_admin.post(f"/api/events/{catalog.event.id}/ticket_types", json=changes)
    assert archived.status_code == 200, archived.get_json()
    replay = logged_in_admin.post(prefix + "/orders", json=intent, headers=headers)
    assert replay.status_code == 200 and replay.get_json() == created.get_json()
    unavailable = logged_in_admin.post(prefix + "/orders", json={**intent, "requestId": str(uuid4())}, headers=headers)
    assert unavailable.status_code == 409, unavailable.get_json()
    db_session.rollback()
    order = db_session.query(Order).one()
    assert order.reservationState == ReservationState.held
    assert db_session.query(OrderItem).filter_by(orderId=order.id).one().typeId == catalog.first.id
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    assert get_capacity_counts(catalog.event, [catalog.first.id])[catalog.first.id].reserved == 1
    assert catalog.first.deleted


def test_live_paid_online_ticket_blocks_date_shift_without_blocking_other_event_edits(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    from services.sales.capacity import PaidTicketsInUseError
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    catalog = capacity_catalog
    order = hold(db_session, catalog, catalog.first, state="consumed", paid=True)
    item = db_session.query(OrderItem).filter_by(orderId=order.id).one()
    # Issuance belongs to stage4; seed its linked, persisted result.
    ticket = Ticket(
        createdDate=NOW, createdById=None, eventId=catalog.event.id, typeId=catalog.first.id,
        code="PAID-DATES", orderItemId=item.id, price=100, promocode="", personName="Visitor",
    )
    db_session.add(ticket)
    db_session.commit()
    dates = ticket.get_dict()["validDates"]
    with pytest.raises(PaidTicketsInUseError):
        catalog.event.update(admin, "Moved", catalog.event.date + timedelta(days=1), commit=False)
    db_session.rollback()
    assert ticket.get_dict()["validDates"] == dates
    catalog.event.update(admin, "Renamed", catalog.event.date, active=False)
    assert catalog.event.name == "Renamed" and not catalog.event.active
    ticket.delete(admin)
    catalog.event.update(admin, catalog.event.name, catalog.event.date + timedelta(days=1))
    assert catalog.event.date == date(2026, 11, 21)


def test_manual_ticket_date_shift_keeps_existing_behavior(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    from data.event import Event
    from data.ticket import Ticket

    catalog = capacity_catalog
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    ticket = Ticket.new(admin, catalog.first, catalog.event, "Manual", "", "", "MANUAL-DATES", 100)
    db_session.commit()
    catalog.event.update(admin, catalog.event.name, catalog.event.date + timedelta(days=1))
    assert ticket.get_dict()["validDates"] == ["2026-11-21"]


@pytest.mark.mysql
def test_paid_date_guard_sees_ticket_issued_after_earlier_snapshot(
    app: Flask, db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production-compatible MySQL REPEATABLE READ")
    from bafser import db_session as session_factory

    from services.sales.capacity import PaidTicketsInUseError
    from data.event import Event
    from data.sales.order import OrderItem
    from data.ticket import Ticket
    from data.user import User

    catalog = capacity_catalog
    with session_factory.create_session() as reader:
        reader.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        assert reader.query(Ticket).count() == 0
        order = hold(db_session, catalog, catalog.first, state="consumed", paid=True)
        item = db_session.query(OrderItem).filter_by(orderId=order.id).one()
        db_session.add(Ticket(
            createdDate=NOW, createdById=None, eventId=catalog.event.id, typeId=catalog.first.id,
            code="CURRENT-PAID-DATES", orderItemId=item.id, price=100, promocode="", personName="Visitor",
        ))
        db_session.commit()
        assert reader.query(Ticket).count() == 0
        event = Event.get(catalog.event.id, for_update=True, db_sess=reader)
        actor = User.get_admin(db_sess=reader)
        assert event is not None and actor is not None
        with pytest.raises(PaidTicketsInUseError):
            event.update(actor, event.name, event.date + timedelta(days=1), commit=False)
        reader.rollback()


def test_period_shrink_rejects_only_holds_on_removed_days(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    from services.sales.capacity import ActiveReservationsError

    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first)
    catalog.event.update(admin, catalog.event.name, catalog.event.date, twoDays=False)
    assert catalog.event.day_count == 1
    catalog.event.update(admin, catalog.event.name, catalog.event.date, twoDays=True)
    hold(db_session, catalog, catalog.second)
    with pytest.raises(ActiveReservationsError):
        catalog.event.update(admin, catalog.event.name, catalog.event.date, twoDays=False, commit=False)
    db_session.rollback()
    assert catalog.event.day_count == 2


def test_unrelated_types_and_future_price_quota_name_edits_remain_available(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first)
    catalog.second.delete(admin)
    catalog.first.update(admin, "New name", 50, quantity=0)
    catalog.first.category.update(admin, "Renamed category")
    catalog.event.update(admin, "Renamed event", catalog.event.date, active=False)
    assert catalog.second.deleted
    assert (catalog.first.name, catalog.first.price, catalog.first.quantity) == ("New name", 50, 0)
    assert not catalog.event.active


def test_manual_creation_warning_includes_holds_and_override_keeps_the_hold(
    db_session: Session, capacity_catalog: CapacityCatalog, logged_in_admin: FlaskClient,
):
    from services.sales.capacity import get_capacity_counts
    from data.event import Event

    catalog = capacity_catalog
    hold(db_session, catalog, catalog.first)
    hold(db_session, catalog, catalog.first)
    payload = {
        "eventId": catalog.event.id, "typeId": catalog.first.id, "personName": "Manual", "personLink": "",
        "promocode": "", "price": 100, "requestId": str(uuid4()),
    }
    response = logged_in_admin.post("/api/tickets", json=payload)
    assert response.status_code == 409, response.get_json()
    assert response.get_json()["details"] == {
        "typeId": catalog.first.id, "quantity": 2, "issuedCount": 0, "reservedCount": 2, "remaining": 0,
    }
    response = logged_in_admin.post("/api/tickets", json={**payload, "allowOverLimit": True})
    assert response.status_code == 200, response.get_json()
    db_session.rollback()
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    counts = get_capacity_counts(catalog.event, [catalog.first.id])[catalog.first.id]
    assert counts.issued == 1 and counts.reserved == 2


def test_online_flag_requires_paid_type_and_configured_seller(
    app: Flask, db_session: Session, admin: User, capacity_catalog: CapacityCatalog, monkeypatch: pytest.MonkeyPatch,
):
    from bafser import PublicError

    from services.sales.config import SalesConfig

    catalog = capacity_catalog
    with app.app_context():
        with pytest.raises(PublicError, match="не настроена"):
            catalog.first.update(admin, catalog.first.name, 100, onlineSaleEnabled=True, commit=False)
        db_session.rollback()
        monkeypatch.setitem(app.config, "SALES_CONFIG", SalesConfig(seller_id=catalog.sale.sellerId))
        with pytest.raises(PublicError, match="платные"):
            catalog.first.update(admin, catalog.first.name, 0, onlineSaleEnabled=True, commit=False)
        db_session.rollback()
        catalog.first.update(admin, catalog.first.name, 100, onlineSaleEnabled=True)
        assert catalog.first.onlineSaleEnabled
        catalog.first.update(admin, catalog.first.name, 120)
        assert catalog.first.onlineSaleEnabled
        catalog.first.update(admin, catalog.first.name, 0, onlineSaleEnabled=False)
        assert catalog.first.price == 0 and not catalog.first.onlineSaleEnabled


def test_protected_catalog_edits_of_retained_online_type_work_with_disabled_partial_config(
    app: Flask, db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
    logged_in_admin: FlaskClient, monkeypatch: pytest.MonkeyPatch, tmp_path,
):
    from data.sales.order import OrderItem
    from services.sales.config import SalesConfig
    from data.sales.states import ReservationState

    catalog = capacity_catalog
    origin = "https://tickets.example.test"
    monkeypatch.setitem(app.config, "SALES_CONFIG", SalesConfig(
        enabled=True, seller_id=catalog.sale.sellerId, public_origin=origin,
        catalog_dir=tmp_path / "public", private_dir=tmp_path / "private",
    ))
    with app.app_context():
        catalog.first.update(admin, catalog.first.name, 100, onlineSaleEnabled=True, commit=False)
        catalog.sale.enabled = True
        db_session.commit()
    cart = {"buyerEmail": "buyer@example.test", "items": [{"clientItemId": "one", "typeId": catalog.first.id, "personName": "Visitor"}]}
    prefix = f"/api/public/sales/v1/{catalog.sale.publicKey}"
    quote = logged_in_admin.post(prefix + "/quotes", json=cart, headers={"Origin": origin})
    assert quote.status_code == 200, quote.get_json()
    order = hold(db_session, catalog, catalog.first)
    item = db_session.query(OrderItem).filter_by(orderId=order.id).one()
    columns = [column.key for column in OrderItem.__table__.columns]
    snapshot = {name: getattr(item, name) for name in columns}
    order_id, item_id = order.id, item.id
    db_session.rollback()
    monkeypatch.setitem(app.config, "SALES_CONFIG", SalesConfig(enabled=False, public_origin=origin))

    url = f"/api/events/{catalog.event.id}/ticket_types"

    def update(**values):
        return logged_in_admin.post(url, json={
            "categoryChanges": [], "typeChanges": [{"action": "update", "id": catalog.first.id, **values}],
        })

    for changes in ({"name": "Renamed while closed"}, {"quantity": 0}, {"price": 150}):
        response = update(**changes)
        assert response.status_code == 200, response.get_json()
        db_session.rollback()
        current = db_session.get(OrderItem, item_id)
        assert current is not None and {name: getattr(current, name) for name in columns} == snapshot
        assert current.order.id == order_id and current.order.reservationState == ReservationState.held
        assert catalog.first.onlineSaleEnabled
    assert (catalog.first.name, catalog.first.quantity, catalog.first.price) == ("Renamed while closed", 0, 150)
    for price in (0, None):
        response = update(price=price)
        assert response.status_code == 409 and response.get_json()["code"] == "online_price_required"

    purchase = logged_in_admin.post(prefix + "/orders", json={
        **cart, "requestId": str(uuid4()), "accessToken": "a" * 64, "quoteHash": quote.get_json()["quoteHash"],
    }, headers={"Origin": origin})
    assert purchase.status_code == 409 and purchase.get_json()["code"] == "sales_closed"
    disabled = update(onlineSaleEnabled=False, price=None)
    assert disabled.status_code == 200, disabled.get_json()
    enabled = update(onlineSaleEnabled=True, price=100)
    assert enabled.status_code == 409 and enabled.get_json()["code"] == "sale_not_configured"
    db_session.rollback()
    assert not catalog.first.onlineSaleEnabled and catalog.first.price is None
    current = db_session.get(OrderItem, item_id)
    assert current is not None and {name: getattr(current, name) for name in columns} == snapshot


@pytest.mark.parametrize("invalid_flag", [0, 1, None, "yes"])
def test_direct_online_flag_update_still_requires_boolean(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog, invalid_flag,
):
    from bafser import PublicError

    with pytest.raises(PublicError, match="логическим"):
        capacity_catalog.first.update(admin, capacity_catalog.first.name, 100, onlineSaleEnabled=invalid_flag, commit=False)
    db_session.rollback()
    assert not capacity_catalog.first.onlineSaleEnabled


def test_catalog_version_and_durable_job_follow_domain_rollback(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog,
):
    from data.sales.jobs import BackgroundJob, JobKind
    from data.event import Event

    catalog = capacity_catalog
    version = catalog.sale.catalogVersion
    job = db_session.query(BackgroundJob).filter_by(kind=JobKind.publish_catalog, referenceId=catalog.sale.id).one()
    generation = job.generation
    catalog.first.update(admin, "Temporary", 150, commit=False)
    assert catalog.sale.catalogVersion > version
    db_session.rollback()
    assert catalog.sale.catalogVersion == version and job.generation == generation
    Event.get(catalog.event.id, for_update=True, db_sess=db_session)
    catalog.first.update(admin, "Persisted", 200)
    assert catalog.sale.catalogVersion > version and job.generation > generation


@pytest.mark.parametrize("record_kind", ["type", "category"])
def test_catalog_signal_does_not_flush_away_the_writer_audit(
    db_session: Session, admin: User, capacity_catalog: CapacityCatalog, record_kind: str,
):
    from bafser import Log

    catalog = capacity_catalog
    record = catalog.first if record_kind == "type" else catalog.first.category
    if record_kind == "type":
        catalog.first.update(admin, "New audited type", 150)
    else:
        catalog.first.category.update(admin, "New audited category")
    log = (
        db_session.query(Log)
        .filter_by(tableName=record.__tablename__, recordId=record.id, actionCode="updated")
        .order_by(Log.id.desc())
        .first()
    )
    assert log is not None
    assert "name" in {change[0] for change in log.changes}


@pytest.mark.mysql
def test_omitted_online_flag_keeps_current_value_under_old_repeatable_read_snapshot(
    app: Flask, capacity_catalog: CapacityCatalog, monkeypatch: pytest.MonkeyPatch,
):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production-compatible MySQL REPEATABLE READ")
    from bafser import db_session as session_factory

    from data.event import Event
    from services.sales.config import SalesConfig
    from data.ticket_type import TicketType
    from data.user import User

    catalog = capacity_catalog
    monkeypatch.setitem(app.config, "SALES_CONFIG", SalesConfig(seller_id=catalog.sale.sellerId))
    with app.app_context(), session_factory.create_session() as reader:
        reader.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        cached = TicketType.get(catalog.first.id, db_sess=reader)
        assert cached is not None and not cached.onlineSaleEnabled
        with session_factory.create_session() as writer:
            event = Event.get(catalog.event.id, for_update=True, db_sess=writer)
            actor = User.get_admin(db_sess=writer)
            variant = TicketType.get(catalog.first.id, for_update=True, db_sess=writer)
            assert event is not None and actor is not None and variant is not None
            variant.update(actor, variant.name, variant.price, onlineSaleEnabled=True)
        assert not cached.onlineSaleEnabled
        actor = User.get_admin(db_sess=reader)
        assert actor is not None
        cached.update(actor, cached.name, cached.price, quantity=3)
        assert cached.onlineSaleEnabled and cached.quantity == 3
