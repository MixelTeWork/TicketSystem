from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from factories import single_day_variant

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.ticket import Ticket
    from data.ticket_type import TicketType
    from data.user import User


@pytest.fixture
def ticket_catalog(db_session: Session, admin: User) -> tuple[Event, TicketType]:
    from data.event import Event

    event = Event.new(admin, "Online ticket adapter", date(2026, 11, 20))
    Event.get(event.id, for_update=True, db_sess=db_session)
    variant = single_day_variant(admin, event, "Main", 100, datetime(2026, 11, 19))
    db_session.commit()
    return event, variant


@pytest.fixture
def paid_ticket(db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType]) -> Ticket:
    from data.order import Order
    from data.order_item import OrderItem
    from data.sale import Sale
    from data.sales_states import FulfillmentState, PaymentState, ReservationState
    from data.ticket import Ticket

    event, variant = ticket_catalog
    now = datetime(2026, 11, 19, 12)
    sale = Sale(eventId=event.id, sellerId=admin.id, publicKey="ticket-model-test", createdAt=now)
    db_session.add(sale)
    db_session.flush()
    order = Order(
        saleId=sale.id,
        publicRef="adfd5d32-3801-4f00-9093-975acdc11340",
        requestId="dd5edfd1-9e48-4ae2-abd8-673028bf04c6",
        requestHash="1" * 64,
        accessTokenHash=b"2" * 32,
        buyerEmail="buyer@example.test",
        total=100,
        createdAt=now,
        expiresAt=now + timedelta(minutes=20),
        accessExpiresAt=now + timedelta(days=1),
        paymentState=PaymentState.paid,
        reservationState=ReservationState.consumed,
        fulfillmentState=FulfillmentState.issued,
        paidAt=now,
        issuedAt=now,
    )
    db_session.add(order)
    db_session.flush()
    item = OrderItem(
        orderId=order.id,
        position=1,
        clientItemId="visitor-1",
        typeId=variant.id,
        typeName=variant.name,
        eventDate=event.date,
        dayOffsets=[0],
        personName="Original visitor",
        personLink="original",
        basePrice=100,
        discountAmount=0,
        finalPrice=100,
    )
    db_session.add(item)
    db_session.flush()
    # Stage4 owns issuance. These tests seed its persisted Ticket/OrderItem result.
    ticket = Ticket(
        createdDate=now,
        createdById=None,
        eventId=event.id,
        typeId=variant.id,
        code="PAID-TICKET",
        orderItemId=item.id,
        price=100,
        promocode="",
        personName=item.personName,
        personLink=item.personLink,
    )
    db_session.add(ticket)
    db_session.commit()
    return ticket


def test_system_ticket_uses_null_creator_and_real_system_audit(db_session: Session, ticket_catalog: tuple[Event, TicketType]):
    from bafser import Log

    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    ticket = Ticket.new(None, variant, event, "Visitor", "", "", "SYSTEM-TICKET", 100, db_sess=db_session)
    ticket_id = ticket.id
    audit = db_session.query(Log).filter_by(tableName="Ticket", recordId=ticket_id, actionCode="added").one()
    assert ticket.createdById is None
    assert ticket.createdBy is None
    assert ticket.orderItemId is None
    assert audit.userId is None
    assert audit.userName == "System"
    db_session.commit()
    db_session.rollback()

    stored = Ticket.get(ticket_id, db_sess=db_session)
    assert stored is not None and stored.createdById is None
    assert db_session.query(Log).filter_by(tableName="Ticket", recordId=ticket_id).one().userId is None


@pytest.mark.parametrize("system", [False, True])
def test_ticket_creation_and_audit_follow_outer_rollback(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType], system: bool
):
    from bafser import Log

    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    event_id = event.id
    previous_number = event.lastTicketNumber
    previous_logs = db_session.query(Log).count()
    Event.get(event_id, for_update=True, db_sess=db_session)
    if system:
        ticket = Ticket.new(None, variant, event, "Visitor", "", "", "", 100, db_sess=db_session)
    else:
        # Existing callers pass the actor and price positionally without a Session.
        ticket = Ticket.new(admin, variant, event, "Visitor", "", "MANUAL", "", 100)
    ticket_id = ticket.id
    assert ticket.code
    assert event.lastTicketNumber == previous_number + 1
    assert ticket.createdById == (None if system else admin.id)
    audit = db_session.query(Log).filter_by(tableName="Ticket", recordId=ticket_id, actionCode="added").one()
    assert audit.userId == (None if system else admin.id)
    assert audit.userName == ("System" if system else admin.name)

    db_session.rollback()

    assert Ticket.get(ticket_id, db_sess=db_session) is None
    assert Event.get(event_id, db_sess=db_session).lastTicketNumber == previous_number
    assert db_session.query(Log).count() == previous_logs


def test_system_ticket_requires_explicit_session(db_session: Session, ticket_catalog: tuple[Event, TicketType]):
    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    with pytest.raises(ValueError, match="explicit db_sess"):
        Ticket.new(None, variant, event, "", "", "", "MISSING-SESSION")
    assert db_session.query(Ticket).count() == 0
    assert event.lastTicketNumber == 0


def test_manual_ticket_preserves_creator_and_financial_editing(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType]
):
    from bafser import Log

    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    ticket = Ticket.new(admin, variant, event, "Manual", "", "", "MANUAL-CREATOR", 100)
    db_session.commit()
    ticket.update(admin, variant.id, "Changed", "changed", "STAFF", 80)
    db_session.commit()
    assert ticket.createdById == admin.id
    assert ticket.orderItemId is None
    assert ticket.price == 80
    assert ticket.promocode == "STAFF"
    created = db_session.query(Log).filter_by(tableName="Ticket", recordId=ticket.id, actionCode="added").one()
    assert created.userId == admin.id


@pytest.mark.parametrize("system", [False, True])
def test_ticket_creation_requires_current_event_lock(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType], system: bool
):
    from bafser import ForUpdateRequiredError, Log

    from data.ticket import Ticket

    event, variant = ticket_catalog
    previous_logs = db_session.query(Log).count()
    with pytest.raises(ForUpdateRequiredError):
        Ticket.new(None if system else admin, variant, event, "", "", "", "NO-LOCK", db_sess=db_session)
    assert db_session.query(Ticket).count() == 0
    assert db_session.query(Log).count() == previous_logs
    assert event.lastTicketNumber == 0


@pytest.mark.parametrize("foreign_record", ["creator", "event", "variant", "session"])
def test_ticket_creation_rejects_foreign_sessions_before_writing(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType], foreign_record: str
):
    from bafser import Log
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.ticket import Ticket
    from data.ticket_type import TicketType
    from data.user import User

    event, variant = ticket_catalog
    previous_logs = db_session.query(Log).count()
    Event.get(event.id, for_update=True, db_sess=db_session)
    with Session(bind=db_session.get_bind()) as foreign_session:
        creator = User.get(admin.id, db_sess=foreign_session) if foreign_record == "creator" else admin
        selected_event = Event.get(event.id, db_sess=foreign_session) if foreign_record == "event" else event
        selected_variant = TicketType.get(variant.id, db_sess=foreign_session) if foreign_record == "variant" else variant
        selected_session = foreign_session if foreign_record == "session" else db_session
        with pytest.raises(ValueError, match="selected session"):
            Ticket.new(creator, selected_variant, selected_event, "", "", "", "FOREIGN", db_sess=selected_session)

    assert db_session.query(Ticket).count() == 0
    assert db_session.query(Log).count() == previous_logs
    assert event.lastTicketNumber == 0


def test_system_ticket_preserves_normal_variant_availability(db_session: Session, ticket_catalog: tuple[Event, TicketType]):
    from data.event import Event
    from data.ticket import Ticket
    from data.ticket_type import VariantUnavailableError

    event, variant = ticket_catalog
    variant.deleted = True
    db_session.commit()
    Event.get(event.id, for_update=True, db_sess=db_session)
    with pytest.raises(VariantUnavailableError):
        Ticket.new(None, variant, event, "", "", "", "ARCHIVED", db_sess=db_session)
    assert db_session.query(Ticket).count() == 0
    assert event.lastTicketNumber == 0


@pytest.mark.parametrize("field", ["price", "promocode", "typeId"])
def test_online_ticket_update_rejects_paid_terms_before_mutating(
    db_session: Session, admin: User, paid_ticket: Ticket, field: str
):
    from bafser import Log

    from data.ticket import OnlineTicketImmutableError

    type_id = -1 if field == "typeId" else paid_ticket.typeId
    promocode = "CHANGED" if field == "promocode" else paid_ticket.promocode
    price = 101 if field == "price" else paid_ticket.price
    assert promocode is not None
    previous_logs = db_session.query(Log).count()
    with pytest.raises(OnlineTicketImmutableError) as error:
        paid_ticket.update(admin, type_id, "Changed", "changed", promocode, price)
    assert error.value.code == "online_ticket_immutable"
    assert error.value.status == 409
    assert paid_ticket.personName == "Original visitor"
    assert paid_ticket.personLink == "original"
    assert paid_ticket.updatedDate is None
    assert db_session.query(Log).count() == previous_logs


@pytest.mark.parametrize("field,value", [("price", 101), ("promocode", "CHANGED"), ("typeId", -1), ("orderItemId", None)])
@pytest.mark.parametrize("expired", [False, True])
def test_orm_updates_cannot_change_online_ticket_financial_columns(
    db_session: Session, paid_ticket: Ticket, field: str, value: int | str | None, expired: bool
):
    from data.ticket import OnlineTicketImmutableError

    if expired:
        db_session.expire(paid_ticket)
    setattr(paid_ticket, field, value)
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()
    assert paid_ticket.price == 100
    assert paid_ticket.promocode == ""
    assert paid_ticket.typeId > 0
    assert paid_ticket.orderItemId is not None


@pytest.mark.parametrize("expired", [False, True])
def test_online_ticket_allows_same_financial_values(db_session: Session, paid_ticket: Ticket, expired: bool):
    original = {field: getattr(paid_ticket, field) for field in ("eventId", "price", "promocode", "typeId", "orderItemId")}
    if expired:
        db_session.expire(paid_ticket)
    for field, value in original.items():
        setattr(paid_ticket, field, value)
    db_session.commit()
    for field, value in original.items():
        assert getattr(paid_ticket, field) == value


@pytest.mark.parametrize("relationship", [False, True])
def test_online_ticket_cannot_be_retargeted_to_another_event(
    db_session: Session, admin: User, paid_ticket: Ticket, relationship: bool
):
    from data.event import Event
    from data.ticket import OnlineTicketImmutableError

    original_event_id = paid_ticket.eventId
    different_event = Event.new(admin, "Different purchase event", date(2026, 11, 21))
    if relationship:
        paid_ticket.event = different_event
    else:
        paid_ticket.eventId = different_event.id
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()
    assert paid_ticket.eventId == original_event_id
    assert paid_ticket.event.id == original_event_id
    assert paid_ticket.orderItem is not None
    assert paid_ticket.orderItem.eventDate == date(2026, 11, 20)


def test_orm_relationships_cannot_change_online_ticket_financial_links(
    db_session: Session, admin: User, paid_ticket: Ticket, ticket_catalog: tuple[Event, TicketType]
):
    from data.event import Event
    from data.ticket import OnlineTicketImmutableError

    event, _ = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    different_variant = single_day_variant(admin, event, "Different", 200, datetime(2026, 11, 19))
    db_session.commit()

    paid_ticket.type = different_variant
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()

    paid_ticket.orderItem = None
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()
    assert paid_ticket.orderItem is not None


def test_manual_ticket_cannot_be_relinked_to_a_purchase_after_insert(
    db_session: Session, admin: User, paid_ticket: Ticket, ticket_catalog: tuple[Event, TicketType]
):
    from data.event import Event
    from data.ticket import OnlineTicketImmutableError, Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    manual = Ticket.new(admin, variant, event, "Manual", "", "", "MANUAL-TICKET", 100)
    db_session.commit()
    manual.orderItemId = paid_ticket.orderItemId
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()
    assert manual.orderItemId is None


def test_online_ticket_visitor_scan_merch_and_soft_delete_preserve_purchase(
    db_session: Session, admin: User, paid_ticket: Ticket, ticket_catalog: tuple[Event, TicketType]
):
    from bafser import Log

    from data.ticket import Ticket

    event, _ = ticket_catalog
    item = paid_ticket.orderItem
    assert item is not None
    item_id = item.id
    order_id = item.orderId
    assert paid_ticket.promocode is not None
    paid_ticket.update(admin, paid_ticket.typeId, "Corrected visitor", "corrected", paid_ticket.promocode, paid_ticket.price)
    db_session.commit()
    assert paid_ticket.personName == "Corrected visitor"
    assert paid_ticket.personLink == "corrected"
    assert paid_ticket.updatedById == admin.id
    assert item.personName == "Original visitor"
    assert item.personLink == "original"
    audit = db_session.query(Log).filter_by(tableName="Ticket", recordId=paid_ticket.id, actionCode="updated").one()
    assert audit.userId == admin.id

    Ticket.get(paid_ticket.id, for_update=True, db_sess=db_session)
    paid_ticket.record_checkin(admin, event.days[0], now=datetime(2026, 11, 20, 9))
    paid_ticket.record_merch_issue(admin, now=datetime(2026, 11, 20, 9))
    paid_ticket.authOnPltf = True
    db_session.commit()
    assert len(paid_ticket.checkins) == 1
    assert paid_ticket.merchIssuedById == admin.id
    assert paid_ticket.authOnPltf is True
    assert paid_ticket.delete(admin, commit=False)
    db_session.commit()

    assert Ticket.get(paid_ticket.id, db_sess=db_session) is None
    stored = Ticket.get(paid_ticket.id, includeDeleted=True, db_sess=db_session)
    assert stored.orderItemId == item_id
    assert stored.orderItem.orderId == order_id
    assert stored.price == 100
    assert stored.orderItem.personName == "Original visitor"
    assert stored.orderItem.order.total == 100
    assert stored.orderItem.ticket.id == stored.id
    assert "buyerEmail" not in stored.get_dict()
    assert "bankId" not in stored.get_dict()
    assert "orderItemId" not in stored.get_dict()


def test_soft_delete_does_not_free_order_item_unique_link(db_session: Session, admin: User, paid_ticket: Ticket):
    from sqlalchemy.exc import IntegrityError

    from data.ticket import Ticket

    item_id = paid_ticket.orderItemId
    assert paid_ticket.delete(admin, commit=False)
    db_session.commit()
    replacement = Ticket(
        createdDate=datetime(2026, 11, 19, 13),
        createdById=None,
        eventId=paid_ticket.eventId,
        typeId=paid_ticket.typeId,
        code="DUPLICATE-POSITION",
        orderItemId=item_id,
        price=100,
    )
    db_session.add(replacement)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(Ticket).filter_by(orderItemId=item_id).count() == 1


@pytest.mark.parametrize("soft_deleted,clear_link", [(False, False), (True, False), (False, True)])
def test_hard_delete_preserves_online_ticket_link_and_purchase_history(
    db_session: Session, admin: User, paid_ticket: Ticket, soft_deleted: bool, clear_link: bool
):
    from sqlalchemy.exc import IntegrityError

    from data.order_item import OrderItem
    from data.ticket import OnlineTicketImmutableError, Ticket

    ticket_id = paid_ticket.id
    item_id = paid_ticket.orderItemId
    assert item_id is not None
    if soft_deleted:
        assert paid_ticket.delete(admin, commit=False)
        db_session.commit()
    if clear_link:
        paid_ticket.orderItemId = None
    db_session.delete(paid_ticket)
    with pytest.raises(OnlineTicketImmutableError):
        db_session.flush()
    db_session.rollback()

    stored = Ticket.get(ticket_id, includeDeleted=True, db_sess=db_session)
    assert stored is not None
    assert stored.orderItemId == item_id
    assert stored.deleted is soft_deleted
    item = OrderItem.get(item_id, db_sess=db_session)
    assert item is not None
    assert item.ticket is stored
    assert item.personName == "Original visitor"
    assert item.finalPrice == 100
    assert item.order.total == 100
    assert item.order.paidAt == datetime(2026, 11, 19, 12)

    replacement = Ticket(
        createdDate=datetime(2026, 11, 19, 13),
        createdById=None,
        eventId=stored.eventId,
        typeId=stored.typeId,
        code="REISSUED-AFTER-DELETE",
        orderItemId=item_id,
        price=100,
    )
    db_session.add(replacement)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(Ticket).filter_by(orderItemId=item_id).one().id == ticket_id


def test_manual_ticket_retains_ordinary_hard_delete(db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType]):
    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    manual = Ticket.new(admin, variant, event, "Manual", "", "", "MANUAL-HARD-DELETE", 100)
    db_session.commit()
    ticket_id = manual.id
    db_session.delete(manual)
    db_session.commit()
    assert Ticket.get(ticket_id, includeDeleted=True, db_sess=db_session) is None
