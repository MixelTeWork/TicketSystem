"""Operator diagnostics and immutable purchase projections; ACL belongs to HTTP."""

from __future__ import annotations

from datetime import datetime
from typing import Any, TypedDict, overload

from bafser import Log, PublicError, UserRole, db_session, get_datetime_utc
from sqlalchemy import and_, exists, func, or_, select
from typing_extensions import NotRequired

from data import Roles
from data.event import Event
from data.sales.jobs import BackgroundJob, JobKind, JobState
from data.sales.order import Order, OrderItem, format_order_number
from data.sales.payment import PaymentAttempt
from data.sales.sale import Sale
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
from data.ticket import Ticket
from data.ticket_type import TicketType
from data.user import User
from integrations.alfa import ACTION_DESCRIPTIONS
from services.sales.config import get_sales_config
from services.sales.delivery import retry_order_delivery
from services.sales.orders import current_payment, lock_order, lock_order_items, lock_order_tickets, lock_payment_attempts, retry_sales_transaction
from services.sales.orders import unchecked_closed_payment
from services.sales.payments import can_resolve_payment_review
from utils.dates import as_utc_naive


class TicketPurchaseData(TypedDict):
    orderNumber: str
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
        "orderNumber": format_order_number(order.id),
        "buyerEmail": order.buyerEmail,
        "bankOrderId": attempt.bankOrderId,
        "bankPosition": item.position,
        "basePrice": item.basePrice,
        "discountAmount": item.discountAmount,
        "finalPrice": item.finalPrice,
        "promoCode": item.promoCode,
    }


class SaleEntry(TypedDict):
    id: int | None
    eventId: int
    eventName: str
    eventDate: str
    eventDeleted: bool
    sellerId: int | None
    sellerName: str | None
    saleKey: str | None
    enabled: bool
    catalogVersion: int
    publishedVersion: int


def configure_sale(event_id: int, seller_id: int, state: str, *, expected: SaleEntry | None = None) -> dict[str, object]:
    """Use the same locked sale switch for the SSH console and the Timeweb launcher."""
    if state not in ("configure", "open", "close"):
        raise ValueError("Invalid sale operation")
    config = get_sales_config()
    if state != "close" and config.seller_id is not None and config.seller_id != seller_id:
        raise PublicError("Продавец не совпадает с настройкой TICKETSYSTEM_SALES_SELLER_ID")
    with db_session.create_session() as session:
        event = Event.get(event_id, for_update=True, includeDeleted=state == "close", db_sess=session)
        admin = User.get_by_login("admin", db_sess=session)
        if event is None or admin is None:
            raise PublicError("Проверьте номер мероприятия и наличие администратора")
        # Compare the selection under the same event lock as the write. Catalog
        # publication alone must not invalidate an operator's confirmation.
        current = None
        if expected is not None or state == "close":
            current = Sale.query(for_update=True, db_sess=session).filter_by(eventId=event.id).first()
        if expected is not None:
            if (
                expected["eventId"] != event.id or expected["eventName"] != event.name or expected["eventDate"] != event.date.isoformat()
                or expected["eventDeleted"] != event.deleted or expected["sellerId"] != seller_id
                or expected["id"] != (current.id if current else None) or expected["enabled"] != bool(current and current.enabled)
            ):
                raise PublicError("Мероприятие или продажа изменились. Проверьте обновлённую карточку.")
        if state == "close":
            # A revoked organizer or an archived event must not prevent a shutdown.
            if current is None or current.sellerId != seller_id:
                raise PublicError("Для этого мероприятия и организатора нет продажи")
            sale = current
            sale.set_enabled(admin, event, enabled=False)
        else:
            seller = User.get(seller_id, db_sess=session)
            if seller is None:
                raise PublicError("Проверьте номер организатора")
            sale = Sale.configure(admin, event, seller)
            if state == "open":
                session.flush()
                sale = Sale.get(sale.id, for_update=True, db_sess=session)
                assert sale is not None
                sale.set_enabled(admin, event, enabled=True)
        result = {"eventId": event.id, "sellerId": sale.sellerId, "saleKey": sale.publicKey, "enabled": sale.enabled}
        session.commit()
        return result


def list_sellers() -> list[tuple[int, str]]:
    """Show eligible account IDs for the initial sales configuration."""
    with db_session.create_session() as session:
        rows = session.execute(
            select(User.id, User.name)
            .join(UserRole, UserRole.userId == User.id)
            .where(User.deleted.is_(False), UserRole.roleId.in_((Roles.manager, Roles.owner)))
            .distinct().order_by(User.id)
        )
        return [(user_id, name) for user_id, name in rows]


def list_sales(*, include_unconfigured: bool = False) -> list[SaleEntry]:
    """Inspect sale switches and the last published catalog version without scheduling any work."""
    seller_id = get_sales_config().seller_id if include_unconfigured else None
    statement = (
        select(Event.id, Event.name, Event.date, Event.deleted, Sale, User.name)
        .select_from(Event)
        .outerjoin(Sale, Sale.eventId == Event.id)
        .outerjoin(User, User.id == func.coalesce(Sale.sellerId, seller_id))
        .order_by(Event.date.desc(), Event.id.desc())
    )
    if include_unconfigured:
        statement = statement.where(or_(Event.deleted.is_(False), Sale.id.is_not(None)))
    else:
        statement = statement.where(Sale.id.is_not(None))
    with db_session.create_session() as session:
        return [
            {
                "id": sale.id if sale else None, "eventId": event_id, "eventName": name, "eventDate": date.isoformat(),
                "eventDeleted": deleted, "sellerId": sale.sellerId if sale else seller_id, "sellerName": seller_name,
                "saleKey": sale.publicKey if sale else None, "enabled": bool(sale and sale.enabled),
                "catalogVersion": sale.catalogVersion if sale else 0, "publishedVersion": sale.publishedVersion if sale else 0,
            }
            for event_id, name, date, deleted, sale, seller_name in session.execute(statement)
        ]


class JobEntry(TypedDict):
    id: int
    generation: int
    kind: str
    referenceId: NotRequired[int]
    state: str
    attempts: int
    errorCode: str | None
    runAfter: str
    leaseUntil: str | None
    lastStartedAt: str | None
    lastFinishedAt: str | None
    lastDurationMs: int | None


def _job_entry(job: BackgroundJob, *, include_reference: bool = False) -> JobEntry:
    entry: JobEntry = {
        "id": job.id,
        "generation": job.generation,
        "kind": job.kind.value,
        "state": job.state.value,
        "attempts": job.attempts,
        "errorCode": job.lastErrorCode,
        "runAfter": _stamp(job.runAfter),
        "leaseUntil": _stamp(job.leaseUntil),
        "lastStartedAt": _stamp(job.lastStartedAt),
        "lastFinishedAt": _stamp(job.lastFinishedAt),
        "lastDurationMs": job.lastDurationMs,
    }
    if include_reference:
        entry["referenceId"] = job.referenceId
    return entry


def list_jobs(*, limit: int = 50, problem_only: bool = True, job_id: int | None = None) -> list[JobEntry]:
    """Developer diagnostics contain IDs and safe codes, never buyer tokens or mail."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid job list limit")
    with db_session.create_session() as session:
        query = BackgroundJob.query(db_sess=session)
        if job_id is not None:
            query = query.filter_by(id=job_id)
        if problem_only:
            query = query.filter(
                or_(BackgroundJob.lastErrorCode.is_not(None), (BackgroundJob.state == JobState.leased) & (BackgroundJob.leaseUntil <= _now()))
            )
        return [
            _job_entry(job, include_reference=True)
            for job in query.order_by(BackgroundJob.updatedAt.desc(), BackgroundJob.id).limit(limit).all()
        ]


def retry_job(job_id: int, *, operator: str = "console", failed_generation: int | None = None) -> bool:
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
        return retry_order_delivery(reference, operator=operator, failed_generation=failed_generation)

    def retry(session):
        job = BackgroundJob.get(job_id, for_update=True, db_sess=session)
        instant = _now()
        if job is None or job.state == JobState.leased and job.leaseUntil is not None and job.leaseUntil > instant:
            return False
        if failed_generation is not None and (job.state != JobState.failed or job.generation != failed_generation):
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


def _needs_refund_review(order: Order, attempt: PaymentAttempt) -> bool:
    return (
        order.attentionCode == "payment_refunded" and order.fulfillmentState == FulfillmentState.issued
        and not attempt.disputed and attempt.errorCode is None and attempt.refundedAmountKopecks > attempt.reviewedRefundKopecks
    )


def review_refund(order_id: int, *, operator: str, amount: int, deleted_ids: list[int]) -> bool:
    """Acknowledge this exact amount and ticket selection without changing bank or ticket data."""
    if not isinstance(operator, str) or not 1 <= len(operator.strip()) <= 128 or not operator.isprintable():
        raise PublicError("Укажите имя оператора", code="invalid_operator")

    def review(session):
        locked = lock_order(session, order_id=order_id)
        if locked is None:
            return False
        order = locked.order
        attempt = current_payment(lock_payment_attempts(order, session))
        if attempt is None or not _needs_refund_review(order, attempt) or amount != attempt.refundedAmountKopecks:
            return False
        tickets = lock_order_tickets(lock_order_items(order, session), session)
        if [ticket.id for ticket in tickets if ticket.deleted] != sorted(deleted_ids):
            return False
        previous = attempt.reviewedRefundKopecks
        attempt.reviewedRefundKopecks = amount
        Log.updated(attempt, None, changes=[
            ("reviewedRefundKopecks", previous, amount), ("operator", None, operator.strip()),
            ("deletedTicketIds", None, sorted(deleted_ids)), ("source", None, "operator_refund_review"),
        ], now=_now(), commit=False, db_sess=session)
        return True

    return retry_sales_transaction(review)


def find_orders(
    query: str | None = None, *, attention_only: bool = False, limit: int = 50, offset: int = 0, group: str = "all",
) -> list[dict[str, object]]:
    """Console-only exact lookup by ID/ref/email/ticket or original bank operation."""
    if type(limit) is not int or not 1 <= limit <= 1000 or query is not None and (not isinstance(query, str) or len(query) > 254):
        raise ValueError("Invalid order search")
    if type(offset) is not int or offset < 0:
        raise ValueError("Invalid order offset")
    with db_session.create_session() as session:
        reviewed = and_(
            Order.attentionCode == "payment_refunded", Order.fulfillmentState == FulfillmentState.issued,
            exists(select(PaymentAttempt.id).where(
                PaymentAttempt.orderId == Order.id, PaymentAttempt.refundedAmountKopecks > 0,
                PaymentAttempt.errorCode.is_(None), PaymentAttempt.disputed.is_(False),
                PaymentAttempt.refundedAmountKopecks == PaymentAttempt.reviewedRefundKopecks,
            )),
        )
        statement = select(Order, Event.name, reviewed).join(Sale, Sale.id == Order.saleId).join(Event, Event.id == Sale.eventId)
        if group == "held":
            statement = statement.where(Order.reservationState == ReservationState.held)
        elif group == "paid":
            statement = statement.where(Order.paidAt.is_not(None))
        elif group == "undelivered":
            statement = statement.where(Order.paidAt.is_not(None), Order.deliveryState != DeliveryState.sent)
        elif group != "all":
            raise ValueError("Invalid order group")
        if query is not None:
            needle = query.strip()
            if needle.startswith("#") and needle[1:].isascii() and needle[1:].isdecimal():
                needle = needle[1:]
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
                    and_(Order.attentionCode.is_not(None), ~reviewed),
                    unchecked_closed_payment(),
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
                                            PaymentState.paid,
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
        rows = session.execute(statement.order_by(Order.createdAt.desc(), Order.id.desc()).offset(offset).limit(limit))
        return [{**_order_summary(order), "eventName": name, "refundReviewed": bool(checked)} for order, name, checked in rows]


class OrderSummary(TypedDict):
    id: int
    orderRef: str
    buyerEmail: str
    paymentState: str
    reservationState: str
    fulfillmentState: str
    deliveryState: str
    attentionCode: str | None
    total: int
    createdAt: str
    expiresAt: str


class OrderDetails(OrderSummary):
    eventName: str
    paidAt: str | None
    issuedAt: str | None
    guidance: str
    actions: list[str]
    payments: list[dict[str, Any]]
    items: list[dict[str, Any]]
    tickets: list[dict[str, Any]]
    deliveryParts: list[dict[str, Any]]
    jobs: list[JobEntry]
    history: NotRequired[list[dict[str, Any]]]


def inspect_order(order_id: int, *, history: bool = False, history_limit: int = 50) -> OrderDetails | None:
    """Inspect immutable facts, current tickets, delivery and optional audit history."""
    from data.sales.delivery import DeliveryPart
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    if type(history_limit) is not int or not 1 <= history_limit <= 1000:
        raise ValueError("Invalid order history limit")
    with db_session.create_session() as session:
        row = session.execute(
            select(Order, Event.name).join(Sale, Sale.id == Order.saleId).join(Event, Event.id == Sale.eventId).where(Order.id == order_id)
        ).one_or_none()
        if row is None:
            return None
        order, event_name = row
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
        result: OrderDetails = {
            **_order_summary(order),
            "eventName": event_name,
            "paidAt": _stamp(order.paidAt),
            "issuedAt": _stamp(order.issuedAt),
            "guidance": _order_guidance(order, jobs, attempts),
            "actions": _order_actions(order, attempts),
            "payments": [
                {
                    "id": attempt.id,
                    "state": attempt.state.value,
                    "bankOrderId": attempt.bankOrderId,
                    "merchantOrderId": attempt.merchantOrderId,
                    "paidKopecks": attempt.paidAmountKopecks,
                    "refundedKopecks": attempt.refundedAmountKopecks,
                    "reviewedRefundKopecks": attempt.reviewedRefundKopecks,
                    "errorCode": attempt.errorCode,
                    "expectedKopecks": attempt.expectedAmountKopecks,
                    "dispatchedAt": _stamp(attempt.dispatchedAt),
                    "checkedAt": _stamp(attempt.checkedAt),
                    "observationState": attempt.observationState,
                    "observationReason": attempt.observationReason,
                    "disputed": attempt.disputed,
                    "providerOrderStatus": attempt.providerOrderStatus,
                    "providerActionCode": attempt.providerActionCode,
                    "providerActionDescription": (
                        ACTION_DESCRIPTIONS.get(attempt.providerActionCode) if attempt.providerActionCode is not None else None
                    ),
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
            "jobs": [_job_entry(job) for job in jobs],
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


@overload
def _stamp(value: datetime) -> str: ...


@overload
def _stamp(value: None) -> None: ...


def _stamp(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") + "Z" if value is not None else None


def _order_summary(order: Order) -> OrderSummary:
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
    attempt = current_payment(attempts)
    if any(item.dispatchedAt is not None for item in attempts):
        actions.append("reconcile")
    if attempt is not None:
        if _needs_refund_review(order, attempt):
            actions.append("review-refund")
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


def _order_guidance(order: Order, jobs: list[BackgroundJob], attempts: list[PaymentAttempt]) -> str:
    if any(item.state == PaymentState.closed and item.bankOrderId and item.checkedAt is None for item in attempts):
        return "Получено уведомление по закрытой попытке оплаты. Выполните сверку заказа с банком."
    if order.attentionCode == "payment_refunded" and order.fulfillmentState == FulfillmentState.issued:
        if attempts and attempts[-1].errorCode:
            return "При последней сверке возврата возникла ошибка. Проверьте задание и повторите сверку."
        if attempts and attempts[-1].reviewedRefundKopecks == attempts[-1].refundedAmountKopecks:
            return "Обработка возврата подтверждена. Оператор и время указаны в истории заказа."
        return "Нажмите С для просмотра состава заказа. В админке удалите только билеты, за которые покупатель получил деньги."
    if order.attentionCode == "bank_invalid_response":
        return "Ответ банка не прошёл проверку. Найдите sales_bank_error с номером заказа в storage/logs/log_errors.log."
    if order.fulfillmentState == FulfillmentState.manual_review or order.attentionCode is not None:
        return "Сверьте исходную транзакцию и историю заказа. Не снимайте ручную проверку и не отмечайте оплату прямым изменением БД."
    if order.paidAt is not None and any(job.kind == JobKind.reconcile_payment and job.state == JobState.failed for job in jobs):
        return "Оплата подтверждена, но последняя фоновая сверка не удалась. Проверьте причину в заданиях и повторите сверку."
    if order.paidAt is not None and order.issuedAt is None:
        return "Оплата подтверждена. Проверьте задание issue_order; повтор задания не должен создавать второй комплект билетов."
    if order.issuedAt is not None and order.deliveryState != DeliveryState.sent:
        return "Билеты выпущены. Проверьте deliver_order и части писем; повтор неизвестной отправки может дать дубликат письма."
    overdue = _now() - order.expiresAt
    if order.reservationState == ReservationState.held and overdue.total_seconds() >= 0:
        minutes = int(overdue.total_seconds() // 60)
        age = f"Срок оплаты истёк {minutes} мин назад." if minutes else "Срок оплаты только что истёк."
        if any(job.kind == JobKind.reconcile_payment and job.state in (JobState.ready, JobState.leased) for job in jobs):
            if minutes >= 30:
                return f"{age} Сверьте операцию в кабинете банка. Фоновая проверка продолжается."
            return f"{age} Воркер ещё сверяет платёж с банком."
        return f"{age} Для снятия брони нужно подтверждение банка, что заказ окончательно закрыт."
    if order.deliveryState == DeliveryState.sent:
        return "Письма отправлены. Если покупатель не получил билеты, сверьте адрес и проверьте состав отправки."
    if order.reservationState == ReservationState.released:
        return "Бронь снята, заказ закрыт без оплаты."
    return "Бронь действует. Дождитесь оплаты или автоматической проверки после окончания срока."
