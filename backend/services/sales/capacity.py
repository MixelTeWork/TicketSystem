from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from bafser import PublicError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from data.event import Event
from data.sales.order import Order, OrderItem
from data.sales.sale import Sale
from data.sales.states import ReservationState
from data.ticket import Ticket
from data.ticket_type import TicketType


class ActiveReservationsError(PublicError):
    code = "active_reservations"
    status = 409


class PaidTicketsInUseError(PublicError):
    code = "paid_tickets_in_use"
    status = 409


@dataclass(frozen=True)
class CapacityCounts:
    issued: int
    reserved: int
    remaining: int | None


def remaining_places(quantity: int | None, issued: int, reserved: int) -> int | None:
    return None if quantity is None else max(0, quantity - issued - reserved)


def get_reserved_counts(session: Session, type_ids: Sequence[int], *, current: bool = False) -> Counter[int]:
    if not type_ids:
        return Counter()
    reserved = (
        select(OrderItem.typeId)
        .join(Order, Order.id == OrderItem.orderId)
        .where(OrderItem.typeId.in_(type_ids), Order.reservationState == ReservationState.held)
    )
    if current:
        return Counter(session.execute(reserved.with_for_update(read=True)).scalars())
    return Counter(dict(session.execute(reserved.add_columns(func.count()).group_by(OrderItem.typeId)).tuples().all()))


def get_capacity_counts(event: Event, type_ids: Sequence[int], *, current: bool = True) -> dict[int, CapacityCounts]:
    """Read occupied places together; expiry alone never releases a reservation.

    Writers hold Event and use current locking reads, including under an older
    MySQL REPEATABLE READ snapshot. A catalog builder passes current=False and
    reads all three queries from its own consistent snapshot without locks.
    """
    if current:
        event.require_for_update()
    selected = sorted(set(type_ids))
    if not selected:
        return {}
    session = event.db_sess
    types = select(TicketType.id, TicketType.quantity).where(TicketType.eventId == event.id, TicketType.id.in_(selected))
    issued = select(Ticket.typeId).where(Ticket.eventId == event.id, Ticket.typeId.in_(selected), Ticket.deleted.is_(False))
    if current:
        types = types.with_for_update(read=True)
    quantities = {type_id: quantity for type_id, quantity in session.execute(types)}
    if set(quantities) != set(selected):
        raise ValueError("Capacity requested for an unknown or foreign ticket variant")
    if current:
        issued_counts = Counter(session.execute(issued.with_for_update(read=True)).scalars())
    else:
        issued_counts = Counter(dict(session.execute(issued.add_columns(func.count()).group_by(Ticket.typeId)).tuples().all()))
    reserved_counts = get_reserved_counts(session, selected, current=current)
    return {
        type_id: CapacityCounts(
            issued=issued_counts[type_id],
            reserved=reserved_counts[type_id],
            remaining=remaining_places(quantity, issued_counts[type_id], reserved_counts[type_id]),
        )
        for type_id, quantity in quantities.items()
    }


def require_no_active_holds(event: Event, *, type_ids: Sequence[int] | None = None) -> None:
    """Reject destructive changes only for promises they would invalidate."""
    event.require_for_update()
    if type_ids is not None and not type_ids:
        return
    statement = (
        select(OrderItem.id)
        .join(Order, Order.id == OrderItem.orderId)
        .join(Sale, Sale.id == Order.saleId)
        .where(Sale.eventId == event.id, Order.reservationState == ReservationState.held)
    )
    if type_ids is not None:
        statement = statement.where(OrderItem.typeId.in_(type_ids))
    if event.db_sess.execute(statement.limit(1).with_for_update(read=True)).first() is not None:
        raise ActiveReservationsError("Изменение затронет действующие онлайн-брони. Остановите продажи и дождитесь их завершения")


def require_no_paid_online_tickets(event: Event) -> None:
    """An ordinary date edit must not silently move a paid visitor's service."""
    event.require_for_update()
    statement = (
        select(Ticket.id)
        .join(OrderItem, OrderItem.id == Ticket.orderItemId)
        .join(Order, Order.id == OrderItem.orderId)
        .where(Ticket.eventId == event.id, Ticket.deleted.is_(False), Order.paidAt.is_not(None))
    )
    if event.db_sess.execute(statement.limit(1).with_for_update(read=True)).first() is not None:
        raise PaidTicketsInUseError("Нельзя перенести даты: выданы оплаченные онлайн-билеты. Перенос требует отдельного согласования")
