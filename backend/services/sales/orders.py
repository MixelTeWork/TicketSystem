from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import TypeVar
from uuid import uuid4

from bafser import Log, PublicError, UserRole, db_session, get_datetime_utc, run_transaction
from sqlalchemy import exists, select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from data import Roles
from data.event import Event
from data.event_day import EventDay
from data.sales.jobs import BackgroundJob, JobKind
from data.sales.order import Order, OrderItem
from data.sales.payment import PaymentAttempt
from data.sales.promo import PromoCode
from data.sales.sale import Sale
from data.sales.states import FulfillmentState, PaymentState, ReservationState
from data.ticket import Ticket
from data.ticket_category import TicketCategory
from data.ticket_type import TicketType
from data.ticket_type_day import TicketTypeDay
from data.user import User
from services.sales.access import hash_order_access_token, matches_order_token
from services.sales.capacity import get_capacity_counts
from services.sales.catalog import queue_catalog_update
from services.sales.config import SalesConfig, get_sales_config
from services.sales.contracts import CartJson, OrderData, OrderIntent, OrderStatusData, QuoteData, validate_cart, validate_intent
from services.sales.pricing import DiscountTerms, PriceInput, PricingResult, calculate_prices
from utils.dates import as_utc_naive

_Result = TypeVar("_Result")


@dataclass(frozen=True)
class ReservationResult:
    order: OrderData
    created: bool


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


def is_lock_conflict(error: DBAPIError) -> bool:
    if error.connection_invalidated or not isinstance(error, OperationalError):
        return False
    return bool(error.orig and error.orig.args and error.orig.args[0] in (1205, 1213))


def retry_sales_transaction(operation: Callable[[Session], _Result]) -> _Result:
    """Retry DB work before COMMIT; commands recover uncertain acknowledgements by ID."""
    return run_transaction(operation, attempts=3, session_factory=db_session.create_session)


def quote_cart(sale_key: str, cart: CartJson, *, config: SalesConfig | None = None, now: datetime | None = None) -> QuoteData:
    config = config or get_sales_config()
    cart = validate_cart(cart, max_items=config.max_tickets)

    def calculate(session: Session) -> QuoteData:
        sale, event = _locked_sale(session, sale_key)
        return _quote_data(_price_cart(sale, event, cart, config, now)[0])

    return retry_sales_transaction(calculate)


def reserve_order(sale_key: str, intent: OrderIntent, *, config: SalesConfig | None = None, now: datetime | None = None) -> OrderData:
    """Return the accepted order, including an authenticated immutable replay."""
    return reserve_order_result(sale_key, intent, config=config, now=now).order


def reserve_order_result(
    sale_key: str,
    intent: OrderIntent,
    *,
    config: SalesConfig | None = None,
    now: datetime | None = None,
    required_buyer_email: str | None = None,
) -> ReservationResult:
    """Keep creation metadata internal so HTTP can distinguish 201 from a replay."""
    config = config or get_sales_config()
    intent = validate_intent(intent, max_items=None)
    fingerprint, secret_hash = _request_hash(intent), hash_order_access_token(intent.accessToken)

    def replay(order: Order) -> ReservationResult:
        if not matches_order_token(order, secret_hash) or order.accessExpiresAt <= _now(now):
            raise _not_found()
        if not hmac.compare_digest(order.requestHash, fingerprint):
            raise PublicError("Содержимое повторного заказа изменилось", status=409, code="idempotency_conflict")
        return ReservationResult(_order_data(order), created=False)

    def reserve(session: Session) -> ReservationResult:
        sale, event = _locked_sale(session, sale_key)
        previous = Order.query(for_update=True, db_sess=session).filter_by(saleId=sale.id, requestId=intent.requestId).first()
        if previous is not None:
            return replay(previous)
        validate_sale_buyer(intent.cart, required_buyer_email)
        pricing, variants, instant = _price_cart(sale, event, intent.cart, config, now)
        if not hmac.compare_digest(pricing.quoteHash, intent.quoteHash):
            raise PublicError(
                "Стоимость или скидка изменились. Подтвердите новый расчёт", status=409, code="quote_changed", details={"quote": _quote_data(pricing)}
            )
        # MySQL DATETIME(0) can round fractional seconds. Use the same explicit
        # precision in the first response and every later database replay.
        created_at = instant.replace(microsecond=0)
        order = Order(
            saleId=sale.id,
            publicRef=str(uuid4()),
            requestId=intent.requestId,
            requestHash=fingerprint,
            accessTokenHash=secret_hash,
            buyerEmail=intent.cart.buyerEmail,
            total=pricing.total,
            createdAt=created_at,
            expiresAt=created_at + timedelta(seconds=config.reservation_seconds),
            accessExpiresAt=created_at + timedelta(seconds=config.access_seconds),
        )
        session.add(order)
        session.flush()
        for position, (visitor, price) in enumerate(zip(intent.cart.items, pricing.items), 1):
            variant, offsets = variants[visitor.typeId]
            promo = price.appliedPromo
            order.items.append(
                OrderItem(
                    orderId=order.id,
                    position=position,
                    clientItemId=visitor.clientItemId,
                    typeId=variant.id,
                    typeName=variant.name,
                    eventDate=event.date,
                    dayOffsets=offsets,
                    personName=visitor.personName,
                    personLink=visitor.personLink,
                    basePrice=price.basePrice,
                    discountAmount=price.discountAmount,
                    finalPrice=price.finalPrice,
                    promoCodeId=promo.promoId if promo else None,
                    promoCode=promo.code if promo else None,
                    promoKind=promo.kind if promo else None,
                    promoValue=promo.value if promo else None,
                    promoVersion=promo.version if promo else None,
                )
            )
        session.flush()
        BackgroundJob.enqueue(JobKind.expire_order, order.id, now=instant, run_after=order.expiresAt, db_sess=session)
        queue_catalog_update(event, now=instant)
        return ReservationResult(_order_data(order), created=True)

    for acknowledgement in range(2):
        try:
            return retry_sales_transaction(reserve)
        except DBAPIError as error:
            conflict_hint = is_lock_conflict(error)
            if not error.connection_invalidated and not conflict_hint:
                raise
            # The current Event lock waits for the old transaction before reading
            # its stable key. A plain snapshot cannot establish the commit result.
            with db_session.create_session() as session:
                sale, _event = _locked_sale(session, sale_key)
                existing = Order.query(for_update=True, db_sess=session).filter_by(saleId=sale.id, requestId=intent.requestId).first()
                if existing is not None:
                    return replay(existing)
            if conflict_hint and not acknowledgement:
                # This same intent can be repriced/rechecked in a fresh transaction.
                continue
            raise PublicError("Результат запроса не подтверждён. Повторите тот же заказ", status=503, code="order_retry_required") from error
    raise RuntimeError("Unreachable reservation acknowledgement recovery")


def validate_sale_buyer(cart: CartJson, required_email: str | None) -> None:
    if required_email is not None and cart.buyerEmail != required_email:
        raise PublicError("Введите согласованный тестовый email", code="stage_buyer_email_required", status=400)


def get_order_status(order_ref: str, access_token: str, *, now: datetime | None = None) -> OrderStatusData:
    secret_hash = hash_order_access_token(access_token)
    with db_session.create_session() as session:
        order = Order.query(db_sess=session).filter_by(publicRef=order_ref).first()
        if order is None or not matches_order_token(order, secret_hash) or order.accessExpiresAt <= _now(now):
            raise _not_found()
        return order.get_status_data()


def release_order_hold(
    order: Order,
    event: Event,
    *,
    source: str,
    now: datetime,
    session: Session,
    audit_details: tuple[tuple[str, object, object], ...] = (),
) -> None:
    previous_payment, previous_reservation = order.paymentState, order.reservationState
    order.paymentState, order.reservationState = PaymentState.closed, ReservationState.released
    Log.updated(
        order,
        None,
        changes=[
            ("paymentState", previous_payment, order.paymentState),
            ("reservationState", previous_reservation, order.reservationState),
            ("source", None, source),
            *audit_details,
        ],
        now=now,
        commit=False,
        db_sess=session,
    )
    queue_catalog_update(event, now=now)


def expire_order(order_id: int, *, now: datetime | None = None) -> bool:
    """Release only an unpaid hold with no payment intent ever committed."""

    def expire(session: Session) -> bool:
        identity = session.execute(select(Sale.eventId).join(Order, Order.saleId == Sale.id).where(Order.id == order_id)).first()
        if identity is None:
            return False
        event = Event.get(identity.eventId, includeDeleted=True, for_update=True, db_sess=session)
        order = Order.get(order_id, for_update=True, db_sess=session)
        if event is None or order is None or order.reservationState != ReservationState.held or order.paidAt is not None:
            return False
        attempt = PaymentAttempt.query(for_update=True, db_sess=session).filter_by(orderId=order.id).first()
        instant = _now(now)
        if order.expiresAt > instant:
            return False
        if attempt is not None or order.paymentState != PaymentState.not_started:
            BackgroundJob.enqueue(JobKind.reconcile_payment, order.id, now=instant, preserve_retry=True, db_sess=session)
            return False
        release_order_hold(order, event, source="reservation_expiry", now=instant, session=session)
        return True

    return retry_sales_transaction(expire)


def issue_order(order_id: int, *, now: datetime | None = None) -> IssueResult:
    """Atomically issue a paid hold, distinguishing replay, not-ready and review."""
    if type(order_id) is not int or order_id < 1:
        return IssueResult(IssueStatus.not_found)

    def issue(session: Session) -> IssueResult:
        locked = lock_order(session, order_id=order_id)
        if locked is None:
            return IssueResult(IssueStatus.not_found)
        event, order = locked.event, locked.order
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

        attempts = lock_payment_attempts(order, session)
        if any(previous.state == PaymentState.closed and previous.bankOrderId and previous.checkedAt is None for previous in attempts[:-1]):
            # Reconciliation enqueues issue_order again after checking the older notification.
            return IssueResult(IssueStatus.not_ready)
        if not _verified_payment(order, attempts):
            return _review(order, "fulfillment_payment_unverified", session, now)
        items = lock_order_items(order, session)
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
        if lock_order_tickets(items, session):
            # An atomic issuer cannot commit links without its issued fact. Never
            # adopt a partial legacy result or recreate a deleted linked ticket.
            return _review(order, "fulfillment_inconsistent", session, now)

        instant = _issue_now(now)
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
            conflict_hint = is_lock_conflict(error)
            if not error.connection_invalidated and not conflict_hint:
                raise

            def recovered(session: Session) -> bool:
                locked = lock_order(session, order_id=order_id)
                return locked is not None and _confirmed_issue(locked.event, locked.order, session)

            if retry_sales_transaction(recovered):
                return IssueResult(IssueStatus.already_issued)
            if not conflict_hint or acknowledgement:
                raise
            # Retry only this same order after its current locked proof was read.
    raise RuntimeError("Unreachable issuance acknowledgement recovery")


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(value or get_datetime_utc())


def _not_found() -> PublicError:
    return PublicError("Заказ или продажа не найдены", status=404, code="sales_not_found")


def _locked_sale(session: Session, key: str) -> tuple[Sale, Event]:
    if re.fullmatch(r"[0-9a-f]{32}", key) is None:
        raise _not_found()
    # This lookup only routes the immutable identity. Every decision uses current reads.
    identity = session.execute(select(Sale.id, Sale.eventId).where(Sale.publicKey == key)).first()
    if identity is None:
        raise _not_found()
    event = Event.get(identity.eventId, includeDeleted=True, for_update=True, db_sess=session)
    sale = Sale.get(identity.id, for_update=True, db_sess=session)
    if event is None or sale is None:
        raise _not_found()
    return sale, event


def _require_open(sale: Sale, event: Event, config: SalesConfig) -> None:
    if not config.configured or not config.enabled or not sale.enabled or event.deleted or sale.sellerId != config.seller_id:
        raise PublicError("Продажа сейчас закрыта", status=409, code="sales_closed")
    # A shared scalar read is current under RR and compatible with checkin FK
    # reads of this same user when the seller also works as a scanner.
    seller = event.db_sess.execute(select(User.id).where(User.id == sale.sellerId, User.deleted.is_(False)).with_for_update(read=True)).first()
    seller_role = event.db_sess.execute(
        select(UserRole.roleId)
        .where(UserRole.userId == sale.sellerId, UserRole.roleId.in_((Roles.manager, Roles.owner)))
        .limit(1)
        .with_for_update(read=True)
    ).first()
    if seller is None or seller_role is None:
        raise PublicError("Продажа сейчас закрыта", status=409, code="sales_closed")


def _price_cart(
    sale: Sale,
    event: Event,
    cart: CartJson,
    config: SalesConfig,
    now: datetime | None,
) -> tuple[PricingResult, dict[int, tuple[TicketType, list[int]]], datetime]:
    validate_cart(cart, max_items=config.max_tickets)
    _require_open(sale, event, config)
    session = event.db_sess
    quantities = Counter(item.typeId for item in cart.items)
    variants = (
        TicketType.query(for_update=True, db_sess=session)
        .filter(
            TicketType.eventId == event.id,
            TicketType.id.in_(sorted(quantities)),
        )
        .order_by(TicketType.id)
        .all()
    )
    if len(variants) != len(quantities):
        raise PublicError("Выбранный вид билета недоступен", status=409, code="ticket_unavailable")
    selected: dict[int, tuple[TicketType, list[int]]] = {}
    for variant in variants:
        category = TicketCategory.get(variant.categoryId, for_update=True, db_sess=session)
        offsets = list(
            session.execute(
                select(EventDay.dayOffset)
                .join(TicketTypeDay, TicketTypeDay.eventDayId == EventDay.id)
                .where(TicketTypeDay.typeId == variant.id, EventDay.eventId == event.id)
                .order_by(EventDay.dayOffset)
                .with_for_update(read=True)
            ).scalars()
        )
        if (
            not variant.onlineSaleEnabled
            or category is None
            or category.eventId != event.id
            or variant.price is None
            or variant.price < 1
            or not offsets
            or any(offset >= event.day_count for offset in offsets)
        ):
            raise PublicError("Выбранный вид билета недоступен", status=409, code="ticket_unavailable")
        selected[variant.id] = variant, offsets
    capacities = get_capacity_counts(event, sorted(quantities))
    unavailable = []
    for type_id, quantity in quantities.items():
        remaining = capacities[type_id].remaining
        if remaining is not None and remaining < quantity:
            unavailable.append(type_id)
    if unavailable:
        raise PublicError("Не осталось достаточного количества билетов", status=409, code="insufficient_capacity", details={"typeIds": unavailable})
    promo_terms = None
    promo = None
    uses = 0
    if cart.promoCode:
        promo = PromoCode.find_current(event.id, cart.promoCode, for_update=True, db_sess=session)
        if promo is None or not promo.enabled:
            raise PublicError("Промокод недоступен или истёк", status=409, code="promo_unavailable")
        uses = promo.usage(event)["remaining"]
        if promo.kind not in ("percent", "fixed"):
            raise ValueError("Invalid persisted promo kind")
        promo_terms = DiscountTerms(promo.id, promo.code, promo.kind, promo.value, promo.version)
    # Event, seller, variants, tickets and promo usage can all wait for a lock.
    # Resolve the business instant only after these reads, on every retry.
    instant = _now(now)
    if promo is not None and promo.expiresAt is not None and promo.expiresAt <= instant:
        raise PublicError("Промокод недоступен или истёк", status=409, code="promo_unavailable")
    inputs = []
    for item in cart.items:
        base_price = selected[item.typeId][0].price
        if base_price is None:
            raise ValueError("A validated online price is missing")
        inputs.append(PriceInput(item.clientItemId, item.typeId, base_price))
    priced = calculate_prices(
        inputs,
        promo_terms,
        uses,
        max_items=config.max_tickets,
    )
    return priced, selected, instant


def _quote_data(pricing: PricingResult) -> QuoteData:
    return {
        "items": [
            {
                "clientItemId": item.clientItemId,
                "typeId": item.typeId,
                "basePrice": item.basePrice,
                "discountAmount": item.discountAmount,
                "finalPrice": item.finalPrice,
                "promoApplied": item.appliedPromo is not None,
            }
            for item in pricing.items
        ],
        "total": pricing.total,
        "discountedCount": pricing.discountedCount,
        "promoLimited": pricing.promo_limited,
        "quoteHash": pricing.quoteHash,
    }


def _order_data(order: Order) -> OrderData:
    return {**_quote_data(order.get_pricing()), **order.get_status_data()}


def _request_hash(intent: OrderIntent) -> str:
    payload = {
        "buyerEmail": intent.cart.buyerEmail,
        "promoCode": intent.cart.promoCode,
        "quoteHash": intent.quoteHash,
        "items": [
            {"clientItemId": item.clientItemId, "typeId": item.typeId, "personName": item.personName, "personLink": item.personLink}
            for item in intent.cart.items
        ],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _issue_now(value: datetime | None) -> datetime:
    return as_utc_naive(get_datetime_utc() if value is None else value).replace(microsecond=0)


@dataclass(frozen=True)
class LockedOrder:
    event: Event
    order: Order


def lock_order(session: Session, *, order_id: int | None = None, order_ref: str | None = None) -> LockedOrder | None:
    """Lock Event → Sale → Order in that order, including for delivery and recovery."""
    if (order_id is None) == (order_ref is None):
        raise ValueError("Provide either an order ID or a public reference")
    criterion = Order.id == order_id if order_id is not None else Order.publicRef == order_ref
    # Only immutable routing identity may come from an ordinary RR snapshot.
    identity = session.execute(select(Order.id, Order.saleId, Sale.eventId).join(Sale, Sale.id == Order.saleId).where(criterion)).one_or_none()
    if identity is None:
        return None
    event = Event.get(identity.eventId, includeDeleted=True, for_update=True, db_sess=session)
    sale = Sale.get(identity.saleId, for_update=True, db_sess=session)
    order = Order.get(identity.id, for_update=True, db_sess=session)
    if event is None or sale is None or order is None:
        return None
    return LockedOrder(event, order)


def lock_payment_attempts(order: Order, session: Session) -> list[PaymentAttempt]:
    return PaymentAttempt.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(PaymentAttempt.number).all()


def unchecked_closed_payment():
    return exists(select(PaymentAttempt.id).where(
        PaymentAttempt.orderId == Order.id, PaymentAttempt.state == PaymentState.closed,
        PaymentAttempt.bankOrderId.is_not(None), PaymentAttempt.checkedAt.is_(None),
    ))


def current_payment(attempts: list[PaymentAttempt]) -> PaymentAttempt | None:
    """Only one attempt may carry money. All predecessors must have been closed unpaid."""
    for number, attempt in enumerate(attempts, 1):
        if attempt.number != number:
            return None
        if number < len(attempts) and (
            attempt.state != PaymentState.closed or attempt.activeSlot is not None or not attempt.bankOrderId or attempt.checkedAt is None
            or attempt.paidAmountKopecks or attempt.refundedAmountKopecks or attempt.disputed
        ):
            return None
    return attempts[-1] if attempts else None


def lock_order_items(order: Order, session: Session) -> list[OrderItem]:
    return OrderItem.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(OrderItem.position).all()


def lock_order_tickets(items: list[OrderItem], session: Session) -> list[Ticket]:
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


def complete_ticket_links(event: Event, items: list[OrderItem], tickets: list[Ticket]) -> bool:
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
    items = lock_order_items(order, session)
    return complete_ticket_links(event, items, lock_order_tickets(items, session))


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
        Log.updated(order, None, changes=changes, now=_issue_now(now), commit=False, db_sess=session)
    return IssueResult(IssueStatus.manual_review, order.attentionCode or code)


def _verified_payment(order: Order, attempts: list[PaymentAttempt]) -> bool:
    attempt = current_payment(attempts)
    if attempt is None or order.paymentState != PaymentState.paid or order.currency != "RUB":
        return False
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
