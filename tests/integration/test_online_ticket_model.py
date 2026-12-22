from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from factories import single_day_variant

if TYPE_CHECKING:
    from flask.testing import FlaskClient
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.sales.payment import PaymentAttempt
    from data.ticket import Ticket
    from data.ticket_type import TicketType
    from data.user import User
    from fixture_types import JsonValue, Login, UserFactory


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
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.sale import Sale
    from data.sales.states import FulfillmentState, PaymentState, ReservationState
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

    from data.sales.order import OrderItem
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


@pytest.fixture
def paid_attempt(db_session: Session, paid_ticket: Ticket) -> PaymentAttempt:
    from data.sales.payment import PaymentAttempt
    from data.sales.states import PaymentState

    item = paid_ticket.orderItem
    assert item is not None
    attempt = PaymentAttempt(
        orderId=item.orderId, number=1, merchantOrderId="purchase-api-attempt", expectedAmountKopecks=10000,
        startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
        createdAt=datetime(2026, 11, 19, 12), state=PaymentState.paid, activeSlot=None,
        bankOrderId="bank-private-order", paidAmountKopecks=10000,
    )
    db_session.add(attempt)
    db_session.commit()
    return attempt


def test_purchase_details_use_historical_payment_after_refund(
    db_session: Session, paid_ticket: Ticket, paid_attempt: PaymentAttempt, logged_in_admin: FlaskClient,
):
    from data.sales.states import PaymentState

    url = f"/api/tickets/{paid_ticket.id}/purchase"
    response = logged_in_admin.get(url)
    assert response.status_code == 200
    assert response.cache_control.private and response.cache_control.no_store
    assert response.get_json() == {
        "buyerEmail": "buyer@example.test",
        "orderNumber": f"{paid_attempt.orderId:08d}",
        "bankOrderId": "bank-private-order", "bankPosition": 1, "basePrice": 100,
        "discountAmount": 0, "finalPrice": 100, "promoCode": None,
    }
    paid_attempt.state = PaymentState.manual_review
    paid_attempt.activeSlot = 1
    paid_attempt.refundedAmountKopecks = 10000
    paid_ticket.orderItem.order.paymentState = PaymentState.manual_review
    db_session.commit()
    assert logged_in_admin.get(url).get_json() == response.get_json()


@pytest.mark.parametrize("problem", ["missing_payment", "ambiguous_payment", "wrong_amount", "wrong_event", "wrong_price"])
def test_purchase_details_reject_inconsistent_links_without_private_values(
    db_session: Session, admin: User, paid_ticket: Ticket, paid_attempt: PaymentAttempt, logged_in_admin: FlaskClient, problem: str,
):
    from data.event import Event
    from data.sales.payment import PaymentAttempt
    from data.sales.states import PaymentState
    from data.ticket import Ticket

    if problem == "missing_payment":
        db_session.execute(PaymentAttempt.__table__.delete().where(PaymentAttempt.id == paid_attempt.id))
    elif problem == "ambiguous_payment":
        db_session.add(PaymentAttempt(
            orderId=paid_attempt.orderId, number=2, merchantOrderId="ambiguous-purchase", expectedAmountKopecks=10000,
            startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
            createdAt=datetime(2026, 11, 19, 13), state=PaymentState.paid, activeSlot=None,
            bankOrderId="another-private-bank-order", paidAmountKopecks=10000,
        ))
    elif problem == "wrong_amount":
        paid_attempt.paidAmountKopecks = 5000
    elif problem == "wrong_event":
        other = Event.new(admin, "Foreign purchase event", date(2026, 11, 21))
        db_session.execute(Ticket.__table__.update().where(Ticket.id == paid_ticket.id).values(eventId=other.id))
    else:
        db_session.execute(Ticket.__table__.update().where(Ticket.id == paid_ticket.id).values(price=80))
    db_session.commit()
    response = logged_in_admin.get(f"/api/tickets/{paid_ticket.id}/purchase")
    assert response.status_code == 409
    assert response.get_json() == {"msg": "Сведения о покупке недоступны", "code": "purchase_data_unavailable"}
    assert response.cache_control.private and response.cache_control.no_store


@pytest.mark.parametrize("role_name,grant,status", [("clerk", True, 200), ("clerk", False, 403), ("usher", True, 403)])
def test_purchase_details_require_page_permission_and_event_access(
    db_session: Session, admin: User, paid_ticket: Ticket, paid_attempt: PaymentAttempt, user_factory: UserFactory, login: Login,
    role_name: str, grant: bool, status: int,
):
    from data import Roles

    actor = user_factory("purchase-viewer", "Purchase viewer", getattr(Roles, role_name))
    if grant:
        actor.add_access(paid_ticket.eventId, admin)
    client = login(actor.login)
    response = client.get(f"/api/tickets/{paid_ticket.id}/purchase")
    assert response.status_code == status
    assert response.cache_control.private and response.cache_control.no_store
    if status != 200:
        assert "buyer@example.test" not in response.get_data(as_text=True)


def test_purchase_manual_null_missing_and_deleted_not_found(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType], paid_ticket: Ticket, logged_in_admin: FlaskClient,
):
    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    manual = Ticket.new(admin, variant, event, "Manual", "", "STAFF", "MANUAL-PURCHASE", 100)
    db_session.commit()
    response = logged_in_admin.get(f"/api/tickets/{manual.id}/purchase")
    assert response.status_code == 200 and response.get_json() is None
    assert logged_in_admin.get("/api/tickets/999999/purchase").status_code == 404
    paid_ticket.delete(admin)
    assert logged_in_admin.get(f"/api/tickets/{paid_ticket.id}/purchase").status_code == 404


def test_online_purchase_flag_and_financial_details_stay_separate(
    paid_ticket: Ticket, paid_attempt: PaymentAttempt, logged_in_admin: FlaskClient,
):
    event_id = paid_ticket.eventId
    listed = logged_in_admin.get(f"/api/events/{event_id}/tickets")
    page = logged_in_admin.post(f"/api/events/{event_id}/tickets/page", json={})
    scan = logged_in_admin.post("/api/check_ticket", json={"eventId": event_id, "code": paid_ticket.code})
    assert listed.status_code == page.status_code == scan.status_code == 200
    for ticket in [listed.get_json()[0], page.get_json()["items"][0], scan.get_json()["ticket"]]:
        assert ticket["onlinePurchase"] is True
        assert not {"orderItemId", "buyerEmail", "bankOrderId", "orderRef", "basePrice", "discountAmount"} & ticket.keys()


def test_online_ticket_edit_allows_omitted_financial_fields_after_type_archival(
    db_session: Session, paid_ticket: Ticket, ticket_catalog: tuple[Event, TicketType], logged_in_admin: FlaskClient,
):
    from data.ticket_type import TicketType

    _, variant = ticket_catalog
    db_session.execute(TicketType.__table__.update().where(TicketType.id == variant.id).values(deleted=True))
    db_session.commit()
    response = logged_in_admin.post(f"/api/tickets/{paid_ticket.id}", json={"personName": "Corrected", "personLink": "corrected"})
    assert response.status_code == 200
    result = response.get_json()
    assert result["onlinePurchase"] is True and result["typeDeleted"] is True
    assert result["personName"] == "Corrected" and result["personLink"] == "corrected"
    assert result["typeId"] == variant.id and result["price"] == 100 and result["promocode"] == ""


@pytest.mark.parametrize("change", [{"price": None}, {"promocode": "CHANGED"}, {"typeId": 999999}])
def test_online_financial_rejection_precedes_variant_and_quota_checks(
    paid_ticket: Ticket, logged_in_admin: FlaskClient, change: dict[str, JsonValue],
):
    response = logged_in_admin.post(f"/api/tickets/{paid_ticket.id}", json={"personName": "Rejected", "personLink": "", **change})
    assert response.status_code == 409 and response.get_json()["code"] == "online_ticket_immutable"


def test_manual_edit_preserves_omitted_money_and_clears_explicit_null(
    db_session: Session, admin: User, ticket_catalog: tuple[Event, TicketType], logged_in_admin: FlaskClient,
):
    from data.event import Event
    from data.ticket import Ticket

    event, variant = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    manual = Ticket.new(admin, variant, event, "Manual", "", "STAFF", "MANUAL-EDIT", 80)
    db_session.commit()
    url = f"/api/tickets/{manual.id}"
    preserved = logged_in_admin.post(url, json={"personName": "Changed", "personLink": ""})
    assert preserved.status_code == 200
    assert preserved.get_json()["price"] == 80 and preserved.get_json()["promocode"] == "STAFF"
    assert preserved.get_json()["typeId"] == variant.id and preserved.get_json()["onlinePurchase"] is False
    cleared = logged_in_admin.post(url, json={"personName": "Changed", "personLink": "", "price": None})
    assert cleared.status_code == 200 and cleared.get_json()["price"] is None


@pytest.mark.parametrize("allow_override", [False, True])
def test_online_transfer_never_offers_quota_override(
    db_session: Session, admin: User, paid_ticket: Ticket, ticket_catalog: tuple[Event, TicketType],
    logged_in_admin: FlaskClient, allow_override: bool,
):
    from data.event import Event

    event, _ = ticket_catalog
    Event.get(event.id, for_update=True, db_sess=db_session)
    full_variant = single_day_variant(admin, event, "Full variant", 50, datetime(2026, 11, 19), quantity=0)
    db_session.commit()
    response = logged_in_admin.post(f"/api/tickets/{paid_ticket.id}", json={
        "personName": "Rejected", "personLink": "", "typeId": full_variant.id, "allowOverLimit": allow_override,
    })
    assert response.status_code == 409 and response.get_json()["code"] == "online_ticket_immutable"


def test_purchase_discount_uses_item_snapshot_after_promo_changes(
    db_session: Session, admin: User, paid_ticket: Ticket, paid_attempt: PaymentAttempt, logged_in_admin: FlaskClient,
):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.payment import PaymentAttempt
    from data.sales.promo import PromoCode
    from data.ticket import Ticket

    event = Event.get(paid_ticket.eventId, for_update=True, db_sess=db_session)
    assert event is not None
    promo = PromoCode.add(admin, event, "AT-PURCHASE", "percent", 20, 4, datetime(2026, 11, 21))
    db_session.flush()
    # Seed the persisted discounted purchase as one coherent fixture. Ordinary
    # writes cannot rewrite financial history, including in the assertions below.
    db_session.execute(OrderItem.__table__.update().where(OrderItem.id == paid_ticket.orderItemId).values(
        finalPrice=80, discountAmount=20, promoCodeId=promo.id, promoCode=promo.code,
        promoKind=promo.kind, promoValue=promo.value, promoVersion=promo.version,
    ))
    db_session.execute(Ticket.__table__.update().where(Ticket.id == paid_ticket.id).values(price=80, promocode=promo.code))
    db_session.execute(Order.__table__.update().where(Order.id == paid_attempt.orderId).values(total=80))
    db_session.execute(PaymentAttempt.__table__.update().where(PaymentAttempt.id == paid_attempt.id).values(
        expectedAmountKopecks=8000, paidAmountKopecks=8000,
    ))
    db_session.commit()
    changed = logged_in_admin.post(f"/api/events/{event.id}/promo_codes/{promo.id}", json={
        "code": "FUTURE-CODE", "kind": "fixed", "value": 10, "maxUses": 4,
        "expiresAt": "2026-11-21T00:00:00Z", "enabled": False, "version": promo.version,
    })
    assert changed.status_code == 200
    purchase = logged_in_admin.get(f"/api/tickets/{paid_ticket.id}/purchase")
    assert purchase.status_code == 200
    assert purchase.get_json()["promoCode"] == "AT-PURCHASE"
    assert purchase.get_json()["basePrice"] == 100
    assert purchase.get_json()["discountAmount"] == 20 and purchase.get_json()["finalPrice"] == 80


@pytest.mark.parametrize("path,method", [
    ("/api/tickets/1/purchase", "GET"), ("/api/events/1/promo_codes", "GET"),
    ("/api/events/1/promo_codes", "POST"), ("/api/events/1/promo_codes/1", "POST"),
])
def test_internal_sales_routes_require_login(client: FlaskClient, path: str, method: str):
    response = client.open(path, method=method, json={})
    assert response.status_code == 401
    assert response.cache_control.private and response.cache_control.no_store
