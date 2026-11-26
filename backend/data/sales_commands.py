from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypeVar
from uuid import uuid4

from bafser import Log, PublicError, UserRole, db_session, get_datetime_utc, run_transaction
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session

from data._roles import Roles
from data.background_job import BackgroundJob, JobKind
from data.capacity import get_capacity_counts
from data.catalog_state import queue_catalog_update
from data.event import Event
from data.event_day import EventDay
from data.order import Order
from data.order_item import OrderItem
from data.payment_attempt import PaymentAttempt
from data.pricing import DiscountTerms, PricedItem, PriceInput, PricingResult, calculate_prices, summarize_prices
from data.promo_code import PromoCode
from data.sale import Sale
from data.sales_config import SalesConfig, get_sales_config
from data.sales_contracts import CartJson, OrderData, OrderIntent, OrderStatusData, QuoteData, validate_cart, validate_intent
from data.sales_states import PaymentState, ReservationState
from data.ticket_category import TicketCategory
from data.ticket_type import TicketType
from data.ticket_type_day import TicketTypeDay
from data.user import User
from utils.dates import as_utc_naive

_Result = TypeVar("_Result")


@dataclass(frozen=True)
class ReservationResult:
    order: OrderData
    created: bool


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(value or get_datetime_utc())


def _not_found() -> PublicError:
    return PublicError("Заказ или продажа не найдены", status=404, code="sales_not_found")


def retry_sales_transaction(operation: Callable[[Session], _Result]) -> _Result:
    """Retry DB work before COMMIT; commands recover uncertain acknowledgements by ID."""
    return run_transaction(operation, attempts=3)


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
        "quoteHash": pricing.quoteHash,
    }


def _order_pricing(order: Order) -> PricingResult:
    # Reconstruct the accepted quote from immutable financial facts, without consulting live prices/promos.
    positions = OrderItem.query(for_update=True, db_sess=order.db_sess).filter_by(orderId=order.id).order_by(OrderItem.position).all()
    items = tuple(
        PricedItem(
            item.clientItemId,
            item.typeId,
            item.basePrice,
            item.discountAmount,
            item.finalPrice,
            _item_discount(item),
        )
        for item in positions
    )
    result = summarize_prices(items)
    if result.total != order.total:
        raise ValueError("Order total does not match its immutable positions")
    return result


def _item_discount(item: OrderItem) -> DiscountTerms | None:
    if not item.discountAmount:
        return None
    if (
        item.promoCodeId is None
        or item.promoCode is None
        or item.promoKind not in ("percent", "fixed")
        or item.promoValue is None
        or item.promoVersion is None
    ):
        raise ValueError("Order position is missing its discount facts")
    return DiscountTerms(item.promoCodeId, item.promoCode, item.promoKind, item.promoValue, item.promoVersion)


def _status_data(order: Order) -> OrderStatusData:
    return {
        "orderRef": order.publicRef,
        "orderNumber": str(order.id).zfill(8),
        "expiresAt": order.expiresAt.isoformat(timespec="seconds") + "Z",
        "reservationState": order.reservationState.value,
        "paymentState": order.paymentState.value,
        "fulfillmentState": order.fulfillmentState.value,
        "deliveryState": order.deliveryState.value,
        "total": order.total,
        "currency": order.currency,
        "attentionCode": order.attentionCode,
    }


def _order_data(order: Order) -> OrderData:
    return {**_quote_data(_order_pricing(order)), **_status_data(order)}


def hash_order_access_token(token: str) -> bytes:
    if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise _not_found()
    return hashlib.sha256(bytes.fromhex(token)).digest()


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
) -> ReservationResult:
    """Keep creation metadata internal so HTTP can distinguish 201 from a replay."""
    config = config or get_sales_config()
    intent = validate_intent(intent, max_items=None)
    fingerprint, secret_hash = _request_hash(intent), hash_order_access_token(intent.accessToken)

    def replay(order: Order) -> ReservationResult:
        if not hmac.compare_digest(order.accessTokenHash, secret_hash) or order.accessExpiresAt <= _now(now):
            raise _not_found()
        if not hmac.compare_digest(order.requestHash, fingerprint):
            raise PublicError("Содержимое повторного заказа изменилось", status=409, code="idempotency_conflict")
        return ReservationResult(_order_data(order), created=False)

    def reserve(session: Session) -> ReservationResult:
        sale, event = _locked_sale(session, sale_key)
        previous = Order.query(for_update=True, db_sess=session).filter_by(saleId=sale.id, requestId=intent.requestId).first()
        if previous is not None:
            return replay(previous)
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
            code = error.orig.args[0] if error.orig is not None and error.orig.args else None
            conflict_hint = isinstance(error, OperationalError) and not error.connection_invalidated and code in (1205, 1213)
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


def get_order_status(order_ref: str, access_token: str, *, config: SalesConfig | None = None, now: datetime | None = None) -> OrderStatusData:
    secret_hash = hash_order_access_token(access_token)
    with db_session.create_session() as session:
        order = Order.query(db_sess=session).filter_by(publicRef=order_ref).first()
        if order is None or not hmac.compare_digest(order.accessTokenHash, secret_hash) or order.accessExpiresAt <= _now(now):
            raise _not_found()
        return _status_data(order)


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
        previous_reservation, previous_payment = order.reservationState, order.paymentState
        order.reservationState = ReservationState.released
        order.paymentState = PaymentState.closed
        Log.updated(
            order,
            None,
            changes=[
                ("reservationState", previous_reservation, order.reservationState),
                ("paymentState", previous_payment, order.paymentState),
                ("source", None, "reservation_expiry"),
            ],
            now=instant,
            commit=False,
            db_sess=session,
        )
        queue_catalog_update(event, now=instant)
        return True

    return retry_sales_transaction(expire)
