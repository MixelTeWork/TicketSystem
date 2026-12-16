from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from queue import SimpleQueue
from threading import Barrier, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

from bafser import Log, PublicError, db_session as session_factory
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import DBAPIError, OperationalError

from data.sales.jobs import BackgroundJob, JobKind
from data.event import Event
from data.event_day import EventDay
from data.sales.order import Order
from services.sales.orders import issue_order
from data.sales.order import OrderItem
from data.sales.payment import PaymentAttempt
from data.sales.sale import Sale
from services.sales.orders import reserve_order
from data.sales.states import FulfillmentState, PaymentState, ReservationState
from data.ticket import Ticket
from data.ticket_type import TicketType
from data.ticket_type_day import TicketTypeDay
from test_sales_commands import NOW, SalesContext, _cart, _intent, sales_context as sales_context

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

    from data.user import User


PAID_AT = NOW + timedelta(minutes=5)
ISSUED_AT = NOW + timedelta(minutes=10)


@dataclass(frozen=True)
class OrderContext:
    order_id: int
    event_id: int
    sale_id: int
    item_ids: tuple[int, ...]
    type_ids: tuple[int, ...]
    total: int
    catalog_version: int
    ticket_number: int


@pytest.fixture
def reserved_order(db_session: Session, sales_context: SalesContext) -> OrderContext:
    context = sales_context
    intent = _intent(context, _cart(context, type_ids=context.type_ids, promo="ДРУГ-20"))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    db_session.rollback()
    order = Order.query(db_sess=db_session).filter_by(publicRef=accepted["orderRef"]).one()
    event = Event.get(context.event_id, db_sess=db_session)
    sale = Sale.get(context.sale_id, db_sess=db_session)
    assert event is not None and sale is not None
    items = OrderItem.query(db_sess=db_session).filter_by(orderId=order.id).order_by(OrderItem.position).all()
    result = OrderContext(
        order.id, event.id, sale.id, tuple(item.id for item in items), tuple(item.typeId for item in items),
        order.total, sale.catalogVersion, event.lastTicketNumber,
    )
    db_session.rollback()
    return result


def _mark_paid(
    session: Session, context: OrderContext, *, include_attempt: bool = True,
    attempt_state: PaymentState = PaymentState.paid, paid_amount: int | None = None,
    refunded_amount: int = 0, expected_extra: int = 0, missing_bank: bool = False,
) -> None:
    event = Event.get(context.event_id, for_update=True, db_sess=session)
    assert event is not None
    Sale.get(context.sale_id, for_update=True, db_sess=session)
    order = Order.get(context.order_id, for_update=True, db_sess=session)
    assert order is not None
    order.paymentState = PaymentState.paid
    order.paidAt = PAID_AT
    if include_attempt:
        expected = context.total * 100 + expected_extra
        session.add(PaymentAttempt(
            orderId=order.id, number=1, merchantOrderId=uuid4().hex,
            startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
            expectedAmountKopecks=expected, createdAt=NOW + timedelta(minutes=1),
            state=attempt_state, activeSlot=None if attempt_state in (PaymentState.paid, PaymentState.closed) else 1,
            bankOrderId=None if missing_bank else str(uuid4()), paidAmountKopecks=expected if paid_amount is None else paid_amount,
            refundedAmountKopecks=refunded_amount,
        ))
    session.commit()


@pytest.fixture
def paid_order(db_session: Session, reserved_order: OrderContext) -> OrderContext:
    _mark_paid(db_session, reserved_order)
    return reserved_order


def _order(session: Session, context: OrderContext) -> Order:
    session.rollback()
    order = Order.get(context.order_id, db_sess=session)
    assert order is not None
    return order


def _tickets(session: Session, context: OrderContext) -> list[Ticket]:
    return Ticket.query(includeDeleted=True, db_sess=session).filter(Ticket.orderItemId.in_(context.item_ids)).order_by(Ticket.id).all()


def _delivery(session: Session, context: OrderContext) -> BackgroundJob | None:
    return BackgroundJob.query(db_sess=session).filter_by(kind=JobKind.deliver_order, referenceId=context.order_id).first()


def test_complete_paid_order_issues_one_atomic_linked_set(db_session: Session, paid_order: OrderContext):
    context = paid_order
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    order = _order(db_session, context)
    assert order.paidAt == PAID_AT and order.issuedAt == ISSUED_AT
    assert order.reservationState == ReservationState.consumed and order.fulfillmentState == FulfillmentState.issued
    items = OrderItem.query(db_sess=db_session).filter_by(orderId=order.id).all()
    tickets = _tickets(db_session, context)
    assert len(tickets) == len(items) == 3
    by_item = {ticket.orderItemId: ticket for ticket in tickets}
    for item in items:
        ticket = by_item[item.id]
        assert ticket.eventId == context.event_id and ticket.typeId == item.typeId
        assert ticket.price == item.finalPrice and ticket.promocode == (item.promoCode or "")
        assert ticket.personName == item.personName and ticket.personLink == item.personLink
        assert ticket.createdById is None and ticket.createdDate == ISSUED_AT and ticket.code
        audit = Log.query(db_sess=db_session).filter_by(tableName=Ticket.__tablename__, recordId=ticket.id).one()
        assert audit.userId is None and audit.actionCode == "added"
        assert any(key == "orderItemId" and new == item.id for key, _old, new in audit.changes)
    event = Event.get(context.event_id, db_sess=db_session)
    sale = Sale.get(context.sale_id, db_sess=db_session)
    assert event is not None and event.lastTicketNumber == context.ticket_number + len(items)
    assert sale is not None and sale.catalogVersion == context.catalog_version + 1
    delivery = _delivery(db_session, context)
    assert delivery is not None and delivery.generation == 1 and delivery.runAfter == ISSUED_AT
    # Stable issuedAt/links already record this result; no duplicate Order creation log.
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order.id).count() == 0


def test_paid_promise_honors_archived_and_changed_future_sale_terms(
    db_session: Session, admin: User, paid_order: OrderContext,
):
    context = paid_order
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    sale = Sale.get(context.sale_id, for_update=True, db_sess=db_session)
    assert event is not None and sale is not None
    event.active = False
    sale.enabled = False
    for variant in TicketType.query(for_update=True, db_sess=db_session).filter(TicketType.id.in_(context.type_ids)).all():
        variant.refresh_current_relations(event)
        variant.deleted = True
        variant.category.deleted = True
        variant.onlineSaleEnabled = False
        variant.quantity = 0
        variant.price = 999
    db_session.commit()
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    variant = TicketType.get(context.type_ids[0], includeDeleted=True, for_update=True, db_sess=db_session)
    assert event is not None and variant is not None
    variant.refresh_current_relations(event)
    with pytest.raises(PublicError):
        Ticket.new(admin, variant, event, "Manual visitor", "", "", "", db_sess=db_session)
    db_session.rollback()
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    order = _order(db_session, context)
    assert order.fulfillmentState == FulfillmentState.issued
    assert sum(ticket.price for ticket in _tickets(db_session, context)) == context.total


def test_issued_replay_preserves_deleted_tickets_and_later_refund(db_session: Session, paid_order: OrderContext):
    context = paid_order
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    _order(db_session, context)
    codes = {ticket.code for ticket in _tickets(db_session, context)}
    for ticket in _tickets(db_session, context):
        ticket.deleted = True
    attempt = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=context.order_id).one()
    attempt.refundedAmountKopecks = 100
    # Once every ticket is deleted, a future schedule change does not rewrite issuance history.
    event = Event.get(context.event_id, db_sess=db_session)
    assert event is not None
    event.date += timedelta(days=1)
    db_session.commit()
    assert issue_order(context.order_id, now=ISSUED_AT + timedelta(days=1)).issued is True
    order = _order(db_session, context)
    tickets = _tickets(db_session, context)
    assert order.issuedAt == ISSUED_AT and order.fulfillmentState == FulfillmentState.issued
    assert {ticket.code for ticket in tickets} == codes and all(ticket.deleted for ticket in tickets)
    delivery = _delivery(db_session, context)
    assert delivery is not None and delivery.generation == 1


def test_unpaid_order_remains_available_for_later_payment(db_session: Session, reserved_order: OrderContext):
    context = reserved_order
    assert issue_order(context.order_id, now=ISSUED_AT).issued is False
    order = _order(db_session, context)
    assert order.fulfillmentState == FulfillmentState.pending and order.reservationState == ReservationState.held
    assert order.paidAt is None and order.attentionCode is None
    assert not _tickets(db_session, context) and _delivery(db_session, context) is None
    _mark_paid(db_session, context)
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True


@pytest.mark.parametrize("problem", ["missing", "partial", "expected", "refund", "pending", "bank_id", "multiple", "order_state"])
def test_contradictory_paid_facts_need_review_without_issuing(
    db_session: Session, reserved_order: OrderContext, problem: str,
):
    context = reserved_order
    _mark_paid(
        db_session, context, include_attempt=problem != "missing", paid_amount=100 if problem == "partial" else None,
        expected_extra=100 if problem == "expected" else 0, refunded_amount=100 if problem == "refund" else 0,
        attempt_state=PaymentState.pending if problem == "pending" else PaymentState.paid, missing_bank=problem == "bank_id",
    )
    if problem == "multiple":
        db_session.add(PaymentAttempt(
            orderId=context.order_id, number=2, merchantOrderId=uuid4().hex,
            startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
            expectedAmountKopecks=context.total * 100, createdAt=NOW + timedelta(minutes=2),
            state=PaymentState.closed, activeSlot=None,
        ))
        db_session.commit()
    elif problem == "order_state":
        order = Order.get(context.order_id, for_update=True, db_sess=db_session)
        assert order is not None
        order.paymentState = PaymentState.pending
        db_session.commit()
    assert issue_order(context.order_id, now=ISSUED_AT).issued is False
    order = _order(db_session, context)
    assert order.paidAt == PAID_AT and order.fulfillmentState == FulfillmentState.manual_review
    assert order.attentionCode == "fulfillment_payment_unverified"
    assert not _tickets(db_session, context) and _delivery(db_session, context) is None
    logs = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order.id).all()
    assert len(logs) == 1 and logs[0].userId is None
    assert {key for key, _old, _new in logs[0].changes} == {"fulfillmentState", "attentionCode", "source"}
    assert issue_order(context.order_id, now=ISSUED_AT + timedelta(minutes=1)).issued is False
    db_session.rollback()
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=context.order_id).count() == 1


@pytest.mark.parametrize("condition", ["released", "manual_review"])
def test_issuer_never_reacquires_or_clears_manual_attention(db_session: Session, paid_order: OrderContext, condition: str):
    context = paid_order
    order = Order.get(context.order_id, for_update=True, db_sess=db_session)
    assert order is not None
    order.attentionCode = "existing_review"
    if condition == "released":
        order.reservationState = ReservationState.released
    else:
        order.fulfillmentState = FulfillmentState.manual_review
    db_session.commit()
    assert issue_order(context.order_id, now=ISSUED_AT).issued is False
    order = _order(db_session, context)
    assert order.attentionCode == "existing_review" and order.fulfillmentState == FulfillmentState.manual_review
    assert order.reservationState == (ReservationState.released if condition == "released" else ReservationState.held)
    assert not _tickets(db_session, context)


@pytest.mark.parametrize("change", ["date", "days", "deleted_event"])
def test_changed_promised_service_needs_review(db_session: Session, paid_order: OrderContext, change: str):
    context = paid_order
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    # Direct SQL models an unsupported/pre-existing graph, bypassing ordinary hold guards deliberately.
    if change == "date":
        db_session.execute(update(Event).where(Event.id == context.event_id).values(date=NOW.date() + timedelta(days=20)))
    elif change == "deleted_event":
        db_session.execute(update(Event).where(Event.id == context.event_id).values(deleted=True))
    else:
        day_id = db_session.execute(select(EventDay.id).where(EventDay.eventId == context.event_id, EventDay.dayOffset == 1)).scalar_one()
        connection = db_session.connection()
        connection.execute(delete(TicketTypeDay.__table__).where(TicketTypeDay.typeId == context.type_ids[0]))
        connection.execute(TicketTypeDay.__table__.insert().values(typeId=context.type_ids[0], eventDayId=day_id))
    db_session.commit()
    assert issue_order(context.order_id, now=ISSUED_AT).issued is False
    order = _order(db_session, context)
    assert order.paidAt == PAID_AT and order.attentionCode == "fulfillment_promise_changed"
    assert order.fulfillmentState == FulfillmentState.manual_review and not _tickets(db_session, context)


@pytest.mark.parametrize("complete,deleted", [(False, False), (False, True), (True, False)])
def test_preexisting_links_are_not_adopted_or_duplicated(
    db_session: Session, paid_order: OrderContext, complete: bool, deleted: bool,
):
    context = paid_order
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    assert event is not None
    items = OrderItem.query(db_sess=db_session).filter_by(orderId=context.order_id).order_by(OrderItem.position).all()
    selected = items if complete else items[:1]
    for item in selected:
        variant = TicketType.get(item.typeId, includeDeleted=True, for_update=True, db_sess=db_session)
        assert variant is not None
        ticket = Ticket._stage_new(
            None, variant, event, item.personName, item.personLink, item.promoCode or "", "", item.finalPrice,
            now=ISSUED_AT, db_sess=db_session, order_item=item,
        )
        ticket.deleted = deleted
    db_session.commit()
    assert issue_order(context.order_id, now=ISSUED_AT).issued is False
    order = _order(db_session, context)
    assert order.issuedAt is None and order.attentionCode == "fulfillment_inconsistent"
    assert len(_tickets(db_session, context)) == len(selected) and _delivery(db_session, context) is None


def test_failure_midway_rolls_back_tickets_numbers_audit_and_outbox(db_session: Session, paid_order: OrderContext, monkeypatch):
    context = paid_order
    original = Ticket._stage_new
    calls = 0

    def fail_second(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Simulated failure after the first ticket flush")
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Ticket, "_stage_new", staticmethod(fail_second))
        with pytest.raises(RuntimeError, match="Simulated failure"):
            issue_order(context.order_id, now=ISSUED_AT)
    order = _order(db_session, context)
    assert order.paidAt == PAID_AT and order.issuedAt is None and order.reservationState == ReservationState.held
    assert not _tickets(db_session, context) and _delivery(db_session, context) is None
    assert Log.query(db_sess=db_session).filter_by(tableName=Ticket.__tablename__).count() == 0
    event = Event.get(context.event_id, db_sess=db_session)
    sale = Sale.get(context.sale_id, db_sess=db_session)
    assert event is not None and event.lastTicketNumber == context.ticket_number
    assert sale is not None and sale.catalogVersion == context.catalog_version
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True


@pytest.mark.parametrize("error_code", [1205, 1213])
def test_database_conflict_retries_only_the_whole_issuer(db_session: Session, paid_order: OrderContext, monkeypatch, error_code: int):
    context = paid_order
    original = session_factory.create_session
    injected = False

    def conflicted_factory():
        nonlocal injected
        session = original()
        if not injected:
            injected = True

            def fail_commit():
                raise OperationalError("COMMIT", None, RuntimeError(error_code, "simulated transaction conflict"))

            monkeypatch.setattr(session, "commit", fail_commit)
        return session

    monkeypatch.setattr(session_factory, "create_session", conflicted_factory)
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    order = _order(db_session, context)
    assert order.issuedAt == ISSUED_AT and len(_tickets(db_session, context)) == 3
    assert Log.query(db_sess=db_session).filter_by(tableName=Ticket.__tablename__).count() == 3


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_commit_recovers_links_or_leaves_whole_command_for_retry(
    db_session: Session, paid_order: OrderContext, monkeypatch, committed: bool,
):
    context = paid_order
    original = session_factory.create_session
    injected = False

    def unreliable_factory():
        nonlocal injected
        session = original()
        if not injected:
            injected = True
            real_commit = session.commit

            def lost_acknowledgement():
                if committed:
                    real_commit()
                else:
                    session.rollback()
                raise DBAPIError("COMMIT", None, RuntimeError("simulated lost acknowledgement"), connection_invalidated=True)

            monkeypatch.setattr(session, "commit", lost_acknowledgement)
        return session

    monkeypatch.setattr(session_factory, "create_session", unreliable_factory)
    if committed:
        assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    else:
        with pytest.raises(DBAPIError):
            issue_order(context.order_id, now=ISSUED_AT)
    order = _order(db_session, context)
    assert order.paidAt == PAID_AT and len(_tickets(db_session, context)) == (3 if committed else 0)
    assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    _order(db_session, context)
    assert len(_tickets(db_session, context)) == 3
    delivery = _delivery(db_session, context)
    assert delivery is not None and delivery.generation == 1


def test_runtime_issue_time_is_read_after_current_promise_locks(db_session: Session, paid_order: OrderContext, monkeypatch):
    import services.sales.orders as fulfillment

    context = paid_order
    clock = {"value": ISSUED_AT}
    original = TicketType.refresh_current_relations

    def delayed_refresh(variant: TicketType, event: Event):
        result = original(variant, event)
        clock["value"] += timedelta(minutes=5)
        return result

    monkeypatch.setattr(TicketType, "refresh_current_relations", delayed_refresh)
    monkeypatch.setattr(fulfillment, "get_datetime_utc", lambda: clock["value"])
    assert issue_order(context.order_id).issued is True
    order = _order(db_session, context)
    assert order.issuedAt == ISSUED_AT + timedelta(minutes=15)
    assert all(ticket.createdDate == order.issuedAt for ticket in _tickets(db_session, context))


def test_two_mysql_issuers_create_one_complete_set(app: Flask, db_session: Session, paid_order: OrderContext):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production MySQL current reads and concurrent issuers")
    context = paid_order
    db_session.rollback()
    barrier = Barrier(2)
    results: SimpleQueue[bool | Exception] = SimpleQueue()

    def worker():
        with app.app_context():
            try:
                barrier.wait(timeout=10)
                results.put(issue_order(context.order_id, now=ISSUED_AT).issued)
            except Exception as error:
                results.put(error)

    threads = [Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert [results.get_nowait() for _ in threads] == [True, True]
    _order(db_session, context)
    assert len(_tickets(db_session, context)) == 3
    delivery = _delivery(db_session, context)
    assert delivery is not None and delivery.generation == 1


def test_mysql_old_snapshot_reads_current_paid_fact(app: Flask, db_session: Session, reserved_order: OrderContext, monkeypatch):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production MySQL REPEATABLE READ current reads")
    context = reserved_order
    original = session_factory.create_session
    stale = original()
    before = Order.get(context.order_id, db_sess=stale)
    assert before is not None and before.paidAt is None
    _mark_paid(db_session, context)
    used = False

    def stale_factory():
        nonlocal used
        if not used:
            used = True
            return stale
        return original()

    monkeypatch.setattr(session_factory, "create_session", stale_factory)
    try:
        assert issue_order(context.order_id, now=ISSUED_AT).issued is True
    finally:
        stale.close()
    order = _order(db_session, context)
    assert order.issuedAt == ISSUED_AT and len(_tickets(db_session, context)) == 3
