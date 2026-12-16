"""Operator diagnostics and immutable purchase projections; ACL belongs to HTTP."""

from __future__ import annotations

from datetime import datetime
from typing import TypedDict

from bafser import Log, PublicError, db_session, get_datetime_utc
from sqlalchemy import and_, exists, or_, select

from data.event import Event
from data.sales.jobs import BackgroundJob, JobKind, JobState
from data.sales.order import Order, OrderItem
from data.sales.payment import PaymentAttempt
from data.sales.sale import Sale
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
from data.ticket import Ticket
from data.ticket_type import TicketType
from services.sales.delivery import retry_order_delivery
from services.sales.orders import retry_sales_transaction
from services.sales.payments import can_resolve_payment_review
from utils.dates import as_utc_naive


class TicketPurchaseData(TypedDict):
    orderRef: str
    buyerEmail: str
    bankOrderId: str
    bankPosition: int
    basePrice: int
    discountAmount: int
    finalPrice: int
    promoCode: str | None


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
        ticket.eventId != sale.eventId
        or variant.eventId != event.id
        or ticket.typeId != item.typeId
        or ticket.price != item.finalPrice
        or ticket.promocode != (item.promoCode or "")
        or order.paidAt is None
        or order.issuedAt is None
        or item.position < 1
        or item.basePrice - item.discountAmount != item.finalPrice
        or item.finalPrice < 1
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
        not attempt.bankOrderId
        or attempt.currency != order.currency
        or order.currency != "RUB"
        or attempt.expectedAmountKopecks != expected
        or attempt.paidAmountKopecks != expected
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


def list_jobs(*, limit: int = 50, problem_only: bool = True) -> list[dict[str, object]]:
    """Developer diagnostics contain IDs and safe codes, never buyer tokens or mail."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid job list limit")
    with db_session.create_session() as session:
        query = BackgroundJob.query(db_sess=session)
        if problem_only:
            query = query.filter(
                or_(BackgroundJob.lastErrorCode.is_not(None), (BackgroundJob.state == JobState.leased) & (BackgroundJob.leaseUntil <= _now()))
            )
        return [
            {
                "id": job.id,
                "kind": job.kind.value,
                "referenceId": job.referenceId,
                "state": job.state.value,
                "attempts": job.attempts,
                "errorCode": job.lastErrorCode,
                "runAfter": job.runAfter.isoformat(timespec="seconds") + "Z",
                "leaseUntil": _stamp(job.leaseUntil),
                "lastStartedAt": _stamp(job.lastStartedAt),
                "lastFinishedAt": _stamp(job.lastFinishedAt),
                "lastDurationMs": job.lastDurationMs,
            }
            for job in query.order_by(BackgroundJob.updatedAt.desc(), BackgroundJob.id).limit(limit).all()
        ]


def retry_job(job_id: int, *, operator: str = "console") -> bool:
    """Requeue an explicit operator intent; this cannot clear financial review."""
    if not isinstance(operator, str) or not 1 <= len(operator.strip()) <= 128 or not operator.isprintable():
        raise PublicError("Укажите имя оператора", code="invalid_operator")
    operator = operator.strip()
    with db_session.create_session() as session:
        job = BackgroundJob.get(job_id, db_sess=session)
        if job is None:
            return False
        kind, reference = job.kind, job.referenceId
    if kind == JobKind.deliver_order:
        return retry_order_delivery(reference, operator=operator)

    def retry(session):
        job = BackgroundJob.get(job_id, for_update=True, db_sess=session)
        instant = _now()
        if job is None or job.state == JobState.leased and job.leaseUntil is not None and job.leaseUntil > instant:
            return False
        BackgroundJob.enqueue(job.kind, job.referenceId, now=instant, db_sess=session)
        Log.updated(
            job,
            None,
            changes=[("source", None, "operator_retry"), ("operator", None, operator)],
            now=instant,
            commit=False,
            db_sess=session,
        )
        return True

    return retry_sales_transaction(retry)


def find_orders(query: str | None = None, *, attention_only: bool = False, limit: int = 50) -> list[dict[str, object]]:
    """Console-only exact lookup by ID/ref/email/ticket or original bank operation."""
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    if type(limit) is not int or not 1 <= limit <= 1000 or query is not None and (not isinstance(query, str) or len(query) > 254):
        raise ValueError("Invalid order search")
    with db_session.create_session() as session:
        statement = select(Order)
        if query is not None:
            needle = query.strip()
            if not needle:
                raise ValueError("Order search must not be empty")
            conditions = [
                Order.publicRef == needle,
                Order.buyerEmail == needle,
                exists(
                    select(PaymentAttempt.id).where(
                        PaymentAttempt.orderId == Order.id,
                        or_(PaymentAttempt.bankOrderId == needle, PaymentAttempt.merchantOrderId == needle),
                    )
                ),
                exists(
                    select(Ticket.id)
                    .join(OrderItem, OrderItem.id == Ticket.orderItemId)
                    .where(
                        OrderItem.orderId == Order.id,
                        Ticket.code == needle,
                    )
                ),
            ]
            if needle.isascii() and needle.isdigit() and len(needle) <= 10:
                conditions.append(Order.id == int(needle))
            statement = statement.where(or_(*conditions))
        if attention_only:
            statement = statement.where(
                or_(
                    Order.attentionCode.is_not(None),
                    Order.fulfillmentState == FulfillmentState.manual_review,
                    Order.deliveryState == DeliveryState.failed,
                    and_(Order.expiresAt <= _now(), Order.reservationState == ReservationState.held, Order.paidAt.is_(None)),
                    exists(
                        select(BackgroundJob.id).where(
                            BackgroundJob.referenceId == Order.id,
                            BackgroundJob.state == JobState.failed,
                            or_(
                                and_(
                                    BackgroundJob.kind == JobKind.reconcile_payment,
                                    Order.paymentState.in_(
                                        (
                                            PaymentState.registering,
                                            PaymentState.pending,
                                            PaymentState.unknown,
                                            PaymentState.manual_review,
                                        )
                                    ),
                                ),
                                and_(BackgroundJob.kind == JobKind.issue_order, Order.issuedAt.is_(None), Order.paidAt.is_not(None)),
                                and_(
                                    BackgroundJob.kind == JobKind.deliver_order,
                                    Order.issuedAt.is_not(None),
                                    Order.deliveryState != DeliveryState.sent,
                                ),
                            ),
                        )
                    ),
                )
            )
        rows = session.execute(statement.order_by(Order.createdAt.desc(), Order.id.desc()).limit(limit)).scalars().all()
        return [_order_summary(order) for order in rows]


def inspect_order(order_id: int, *, history: bool = False, history_limit: int = 50) -> dict[str, object] | None:
    """Inspect immutable facts, current tickets, delivery and optional audit history."""
    from data.sales.delivery import DeliveryPart
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    if type(history_limit) is not int or not 1 <= history_limit <= 1000:
        raise ValueError("Invalid order history limit")
    with db_session.create_session() as session:
        order = Order.get(order_id, db_sess=session)
        if order is None:
            return None
        attempts = PaymentAttempt.query(db_sess=session).filter_by(orderId=order_id).order_by(PaymentAttempt.number).all()
        items = OrderItem.query(db_sess=session).filter_by(orderId=order_id).order_by(OrderItem.position).all()
        tickets = session.execute(select(Ticket).where(Ticket.orderItemId.in_([item.id for item in items]))).scalars().all()
        parts = DeliveryPart.query(db_sess=session).filter_by(orderId=order_id).order_by(DeliveryPart.batchNumber, DeliveryPart.partNumber).all()
        jobs = (
            BackgroundJob.query(db_sess=session)
            .filter(
                BackgroundJob.referenceId == order_id,
                BackgroundJob.kind != JobKind.publish_catalog,
            )
            .order_by(BackgroundJob.id)
            .all()
        )
        result: dict[str, object] = {
            **_order_summary(order),
            "paidAt": _stamp(order.paidAt),
            "issuedAt": _stamp(order.issuedAt),
            "guidance": _order_guidance(order, jobs),
            "actions": _order_actions(order, attempts),
            "payments": [
                {
                    "id": attempt.id,
                    "state": attempt.state.value,
                    "bankOrderId": attempt.bankOrderId,
                    "merchantOrderId": attempt.merchantOrderId,
                    "paidKopecks": attempt.paidAmountKopecks,
                    "refundedKopecks": attempt.refundedAmountKopecks,
                    "errorCode": attempt.errorCode,
                    "expectedKopecks": attempt.expectedAmountKopecks,
                    "dispatchedAt": _stamp(attempt.dispatchedAt),
                    "checkedAt": _stamp(attempt.checkedAt),
                    "observationState": attempt.observationState,
                    "observationReason": attempt.observationReason,
                    "disputed": attempt.disputed,
                    "providerOrderStatus": attempt.providerOrderStatus,
                    "providerActionCode": attempt.providerActionCode,
                    "providerPaymentState": attempt.providerPaymentState,
                }
                for attempt in attempts
            ],
            "items": [
                {
                    "id": item.id,
                    "position": item.position,
                    "typeId": item.typeId,
                    "typeName": item.typeName,
                    "basePrice": item.basePrice,
                    "discountAmount": item.discountAmount,
                    "finalPrice": item.finalPrice,
                    "promoCode": item.promoCode,
                }
                for item in items
            ],
            "tickets": [{"id": ticket.id, "orderItemId": ticket.orderItemId, "code": ticket.code, "deleted": ticket.deleted} for ticket in tickets],
            "deliveryParts": [
                {
                    "id": part.id,
                    "batch": part.batchNumber,
                    "number": part.partNumber,
                    "count": part.partCount,
                    "state": part.state.value,
                    "source": part.source,
                    "ticketIds": part.ticketIds,
                    "attempts": part.attempts,
                    "runAfter": _stamp(part.runAfter),
                    "sentAt": _stamp(part.sentAt),
                    "errorCode": part.lastErrorCode,
                }
                for part in parts
            ],
            "jobs": [
                {
                    "id": job.id,
                    "kind": job.kind.value,
                    "state": job.state.value,
                    "attempts": job.attempts,
                    "runAfter": _stamp(job.runAfter),
                    "leaseUntil": _stamp(job.leaseUntil),
                    "errorCode": job.lastErrorCode,
                    "lastStartedAt": _stamp(job.lastStartedAt),
                    "lastFinishedAt": _stamp(job.lastFinishedAt),
                    "lastDurationMs": job.lastDurationMs,
                }
                for job in jobs
            ],
        }
        if history:
            related = (
                (Order.__tablename__, [order_id]),
                (PaymentAttempt.__tablename__, [attempt.id for attempt in attempts]),
                (Ticket.__tablename__, [ticket.id for ticket in tickets]),
                (DeliveryPart.__tablename__, [part.id for part in parts]),
                (BackgroundJob.__tablename__, [job.id for job in jobs]),
            )
            predicates = [and_(Log.tableName == table, Log.recordId.in_(identifiers)) for table, identifiers in related if identifiers]
            rows = Log.query(db_sess=session).filter(or_(*predicates)).order_by(Log.date.desc(), Log.id.desc()).limit(history_limit).all()
            result["history"] = [
                {
                    "id": entry.id,
                    "date": _stamp(entry.date),
                    "table": entry.tableName,
                    "recordId": entry.recordId,
                    "action": entry.actionCode,
                    "userId": entry.userId,
                    "userName": entry.userName,
                    "changes": entry.changes,
                }
                for entry in rows
            ]
        return result


def _unavailable() -> PublicError:
    return PublicError("Сведения о покупке недоступны", code="purchase_data_unavailable", status=409)


def _now() -> datetime:
    return as_utc_naive(get_datetime_utc())


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value is not None else None


def _order_summary(order: Order) -> dict[str, object]:
    return {
        "id": order.id,
        "orderRef": order.publicRef,
        "buyerEmail": order.buyerEmail,
        "paymentState": order.paymentState.value,
        "reservationState": order.reservationState.value,
        "fulfillmentState": order.fulfillmentState.value,
        "deliveryState": order.deliveryState.value,
        "attentionCode": order.attentionCode,
        "total": order.total,
        "createdAt": _stamp(order.createdAt),
        "expiresAt": _stamp(order.expiresAt),
    }


def _order_actions(order: Order, attempts: list[PaymentAttempt]) -> list[str]:
    actions = []
    if len(attempts) == 1:
        attempt = attempts[0]
        if attempt.dispatchedAt is not None:
            actions.append("reconcile")
        if can_resolve_payment_review(order, attempt):
            actions.append("resolve-review")
        if (
            order.reservationState == ReservationState.held
            and order.expiresAt <= _now()
            and order.paidAt is None
            and order.issuedAt is None
            and not (attempt.paidAmountKopecks or attempt.refundedAmountKopecks or attempt.disputed)
        ):
            actions.append("close-unpaid")
    if order.issuedAt is not None and order.fulfillmentState == FulfillmentState.issued:
        actions.append("delivery" if order.deliveryState != DeliveryState.sent else "resend")
    return actions


def _order_guidance(order: Order, jobs: list[BackgroundJob]) -> str:
    if order.fulfillmentState == FulfillmentState.manual_review or order.attentionCode is not None:
        return "Сверьте исходную транзакцию и историю заказа. Не снимайте ручную проверку и не отмечайте оплату прямым изменением БД."
    if order.paidAt is not None and order.issuedAt is None:
        return "Оплата подтверждена. Проверьте задание issue_order; повтор задания не должен создавать второй комплект билетов."
    if order.issuedAt is not None and order.deliveryState != DeliveryState.sent:
        return "Билеты выпущены. Проверьте deliver_order и части писем; повтор неизвестной отправки может дать дубликат письма."
    if order.reservationState == ReservationState.held and order.expiresAt <= _now():
        if any(job.kind == JobKind.reconcile_payment and job.state in (JobState.ready, JobState.leased) for job in jobs):
            return "Срок оплаты истёк. Воркер ещё сверяет платёж с банком."
        return "Срок оплаты истёк. Для снятия брони нужно подтверждение банка, что заказ окончательно закрыт."
    return "Проверьте финансовые факты, текущие билеты и партии писем. История изменений доступна через order --history."
