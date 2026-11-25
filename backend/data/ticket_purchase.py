from typing import TypedDict

from bafser import PublicError
from sqlalchemy import select

from data.event import Event
from data.order import Order
from data.order_item import OrderItem
from data.payment_attempt import PaymentAttempt
from data.sale import Sale
from data.ticket import Ticket
from data.ticket_type import TicketType


class TicketPurchaseData(TypedDict):
    orderRef: str
    buyerEmail: str
    bankOrderId: str
    bankPosition: int
    basePrice: int
    discountAmount: int
    finalPrice: int
    promoCode: str | None


def _unavailable() -> PublicError:
    return PublicError("Сведения о покупке недоступны", code="purchase_data_unavailable", status=409)


def get_ticket_purchase(ticket: Ticket) -> TicketPurchaseData | None:
    """Read historical purchase facts; access control belongs to the internal route."""
    if ticket.orderItemId is None:
        return None
    session = ticket.db_sess
    chain = session.execute(
        select(OrderItem, Order, Sale, TicketType, Event)
        .join(Order, Order.id == OrderItem.orderId)
        .join(Sale, Sale.id == Order.saleId)
        .join(Event, Event.id == Sale.eventId)
        .join(TicketType, TicketType.id == OrderItem.typeId)
        .where(OrderItem.id == ticket.orderItemId)
    ).one_or_none()
    if chain is None:
        raise _unavailable()
    item, order, sale, variant, event = chain
    if (
        ticket.eventId != sale.eventId or variant.eventId != event.id or ticket.typeId != item.typeId
        or ticket.price != item.finalPrice or ticket.promocode != (item.promoCode or "")
        or order.paidAt is None or order.issuedAt is None or item.position < 1
        or item.basePrice - item.discountAmount != item.finalPrice or item.finalPrice < 1
        or (item.discountAmount > 0) != (item.promoCode is not None)
    ):
        raise _unavailable()
    # Payment state may become manual_review after a refund. The original full
    # payment facts, rather than its current state or latest attempt, identify it.
    attempts = session.execute(select(PaymentAttempt).where(PaymentAttempt.orderId == order.id)).scalars().all()
    paid_attempts = [attempt for attempt in attempts if attempt.paidAmountKopecks > 0]
    if len(paid_attempts) != 1:
        raise _unavailable()
    attempt = paid_attempts[0]
    expected = order.total * 100
    if (
        not attempt.bankOrderId or attempt.currency != order.currency or order.currency != "RUB"
        or attempt.expectedAmountKopecks != expected or attempt.paidAmountKopecks != expected
        or not 0 <= attempt.refundedAmountKopecks <= attempt.paidAmountKopecks
    ):
        raise _unavailable()
    return {
        "orderRef": order.publicRef,
        "buyerEmail": order.buyerEmail,
        "bankOrderId": attempt.bankOrderId,
        "bankPosition": item.position,
        "basePrice": item.basePrice,
        "discountAmount": item.discountAmount,
        "finalPrice": item.finalPrice,
        "promoCode": item.promoCode,
    }
