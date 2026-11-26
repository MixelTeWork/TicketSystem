from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from bafser import Log, get_datetime_utc
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from data.background_job import BackgroundJob, JobKind
from data.catalog_state import queue_catalog_update
from data.event import Event
from data.order import Order
from data.order_item import OrderItem
from data.payment_attempt import PaymentAttempt
from data.sale import Sale
from data.sales_commands import retry_sales_transaction
from data.sales_states import FulfillmentState, PaymentState, ReservationState
from data.ticket import Ticket
from data.ticket_type import TicketType
from utils.dates import as_utc_naive


class IssueStatus(str, Enum):
    issued = "issued"
    already_issued = "already_issued"
    not_found = "not_found"
    not_ready = "not_ready"
    manual_review = "manual_review"


@dataclass(frozen=True)
class IssueResult:
    status: IssueStatus
    reason: str | None = None

    @property
    def issued(self) -> bool:
        return self.status in (IssueStatus.issued, IssueStatus.already_issued)

    def __bool__(self) -> bool:
        raise TypeError("Use IssueResult.status or issued explicitly")


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(get_datetime_utc() if value is None else value).replace(microsecond=0)


def _locked_order(session: Session, order_id: int) -> tuple[Event, Order] | None:
    # Only immutable routing identity may come from an ordinary RR snapshot.
    identity = session.execute(select(Order.saleId, Sale.eventId).join(Sale, Sale.id == Order.saleId).where(Order.id == order_id)).one_or_none()
    if identity is None:
        return None
    event = Event.get(identity.eventId, includeDeleted=True, for_update=True, db_sess=session)
    sale = Sale.get(identity.saleId, for_update=True, db_sess=session)
    order = Order.get(order_id, for_update=True, db_sess=session)
    if event is None or sale is None or order is None:
        return None
    return event, order


def _items(order: Order, session: Session) -> list[OrderItem]:
    return OrderItem.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(OrderItem.position).all()


def _tickets(items: list[OrderItem], session: Session) -> list[Ticket]:
    if not items:
        return []
    return (
        Ticket.query(includeDeleted=True, for_update=True, db_sess=session)
        .filter(
            Ticket.orderItemId.in_([item.id for item in items]),
        )
        .order_by(Ticket.id)
        .all()
    )


def _complete_links(event: Event, items: list[OrderItem], tickets: list[Ticket]) -> bool:
    if not items or len(items) != len(tickets):
        return False
    by_item = {ticket.orderItemId: ticket for ticket in tickets}
    return all(
        item.id in by_item
        and by_item[item.id].eventId == event.id
        and by_item[item.id].typeId == item.typeId
        and by_item[item.id].price == item.finalPrice
        and by_item[item.id].promocode == (item.promoCode or "")
        for item in items
    )


def _confirmed_issue(event: Event, order: Order, session: Session) -> bool:
    if (
        order.issuedAt is None
        or order.paidAt is None
        or order.fulfillmentState != FulfillmentState.issued
        or order.reservationState != ReservationState.consumed
    ):
        return False
    items = _items(order, session)
    return _complete_links(event, items, _tickets(items, session))


def _review(order: Order, code: str, session: Session, now: datetime | None) -> IssueResult:
    changes: list[tuple[str, object, object]] = []
    if order.fulfillmentState != FulfillmentState.manual_review:
        previous = order.fulfillmentState
        order.fulfillmentState = FulfillmentState.manual_review
        changes.append(("fulfillmentState", previous, order.fulfillmentState))
    if order.attentionCode is None:
        order.attentionCode = code
        changes.append(("attentionCode", None, code))
    if changes:
        changes.append(("source", None, "paid_fulfillment"))
        Log.updated(order, None, changes=changes, now=_now(now), commit=False, db_sess=session)
    return IssueResult(IssueStatus.manual_review, order.attentionCode or code)


def _verified_payment(order: Order, attempts: list[PaymentAttempt]) -> bool:
    if len(attempts) != 1 or order.paymentState != PaymentState.paid or order.currency != "RUB":
        return False
    attempt = attempts[0]
    expected = order.total * 100
    return (
        attempt.state == PaymentState.paid
        and attempt.activeSlot is None
        and bool(attempt.bankOrderId)
        and attempt.currency == order.currency
        and attempt.expectedAmountKopecks == expected
        and attempt.paidAmountKopecks == expected
        and attempt.refundedAmountKopecks == 0
        and not attempt.disputed
    )


def _valid_promise(event: Event, item: OrderItem, variant: TicketType) -> bool:
    offsets = item.dayOffsets
    return (
        not event.deleted
        and item.eventDate == event.date
        and variant.eventId == event.id
        and variant.category is not None
        and variant.category.eventId == event.id
        and isinstance(offsets, list)
        and bool(offsets)
        and all(type(offset) is int and 0 <= offset < event.day_count for offset in offsets)
        and len(set(offsets)) == len(offsets)
        and offsets == variant.day_offsets
        and all(link.day.eventId == event.id for link in variant.days)
    )


def issue_order(order_id: int, *, now: datetime | None = None) -> IssueResult:
    """Atomically issue a paid hold, distinguishing replay, not-ready and review."""
    if type(order_id) is not int or order_id < 1:
        return IssueResult(IssueStatus.not_found)

    def issue(session: Session) -> IssueResult:
        locked = _locked_order(session, order_id)
        if locked is None:
            return IssueResult(IssueStatus.not_found)
        event, order = locked
        if order.fulfillmentState == FulfillmentState.manual_review or order.issuedAt is not None and order.attentionCode is not None:
            return IssueResult(IssueStatus.manual_review, order.attentionCode)
        if order.issuedAt is not None or order.fulfillmentState == FulfillmentState.issued:
            if _confirmed_issue(event, order, session):
                return IssueResult(IssueStatus.already_issued)
            return _review(order, "fulfillment_inconsistent", session, now)
        if order.paidAt is None:
            return IssueResult(IssueStatus.not_ready)
        if order.reservationState != ReservationState.held or order.fulfillmentState != FulfillmentState.pending:
            return _review(order, "fulfillment_inconsistent", session, now)

        attempts = PaymentAttempt.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(PaymentAttempt.id).all()
        if not _verified_payment(order, attempts):
            return _review(order, "fulfillment_payment_unverified", session, now)
        items = _items(order, session)
        if not items or sum(item.finalPrice for item in items) != order.total:
            return _review(order, "fulfillment_inconsistent", session, now)
        identifiers = sorted({item.typeId for item in items})
        variants = (
            TicketType.query(includeDeleted=True, for_update=True, db_sess=session)
            .filter(
                TicketType.id.in_(identifiers),
            )
            .order_by(TicketType.id)
            .all()
        )
        if len(variants) != len(identifiers):
            return _review(order, "fulfillment_promise_changed", session, now)
        by_type = {variant.id: variant.refresh_current_relations(event) for variant in variants}
        if any(not _valid_promise(event, item, by_type[item.typeId]) for item in items):
            return _review(order, "fulfillment_promise_changed", session, now)
        if _tickets(items, session):
            # An atomic issuer cannot commit links without its issued fact. Never
            # adopt a partial legacy result or recreate a deleted linked ticket.
            return _review(order, "fulfillment_inconsistent", session, now)

        instant = _now(now)
        for item in items:
            Ticket._stage_new(
                None,
                by_type[item.typeId],
                event,
                item.personName,
                item.personLink,
                item.promoCode or "",
                "",
                item.finalPrice,
                now=instant,
                db_sess=session,
                order_item=item,
            )
        order.reservationState = ReservationState.consumed
        order.fulfillmentState = FulfillmentState.issued
        order.issuedAt = instant
        BackgroundJob.enqueue(JobKind.deliver_order, order.id, now=instant, db_sess=session)
        queue_catalog_update(event, now=instant)
        return IssueResult(IssueStatus.issued)

    for acknowledgement in range(2):
        try:
            return retry_sales_transaction(issue)
        except DBAPIError as error:
            code = error.orig.args[0] if error.orig is not None and error.orig.args else None
            conflict_hint = isinstance(error, OperationalError) and not error.connection_invalidated and code in (1205, 1213)
            if not error.connection_invalidated and not conflict_hint:
                raise

            def recovered(session: Session) -> bool:
                locked = _locked_order(session, order_id)
                return locked is not None and _confirmed_issue(locked[0], locked[1], session)

            if retry_sales_transaction(recovered):
                return IssueResult(IssueStatus.already_issued)
            if not conflict_hint or acknowledgement:
                raise
            # Retry only this same order after its current locked proof was read.
    raise RuntimeError("Unreachable issuance acknowledgement recovery")
