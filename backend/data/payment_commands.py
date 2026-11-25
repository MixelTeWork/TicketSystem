from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict
from uuid import UUID, uuid4

from bafser import Log, PublicError, db_session, get_datetime_utc
from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from data.background_job import BackgroundJob, JobKind
from data.catalog_state import queue_catalog_update
from data.event import Event
from data.order import Order
from data.order_item import OrderItem
from data.payment_attempt import PaymentAttempt
from data.payment_gateway import (
    PAYMENT_URL_MAX_LENGTH,
    BasketItem,
    GatewayError,
    GatewayState,
    PaymentGateway,
    PaymentLookup,
    PaymentObservation,
    Registration,
    RegistrationIntent,
    valid_amount,
    valid_bank_id,
    valid_merchant_id,
)
from data.sale import Sale
from data.sales_commands import hash_order_access_token, retry_sales_transaction
from data.sales_states import FulfillmentState, PaymentState, ReservationState
from utils.dates import as_utc_naive


class PaymentData(TypedDict):
    orderRef: str
    paymentState: str
    reservationState: str
    expiresAt: str
    paymentUrl: str | None
    attentionCode: str | None


@dataclass(frozen=True)
class _Dispatch:
    order_id: int
    attempt_id: int
    intent: RegistrationIntent


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(value if value is not None else get_datetime_utc())


def _missing() -> PublicError:
    return PublicError("Заказ не найден", code="sales_not_found", status=404)


def _lock_order(session: Session, *, order_id: int | None = None, order_ref: str | None = None) -> tuple[Order, Event]:
    criterion = Order.id == order_id if order_id is not None else Order.publicRef == order_ref
    identity = session.execute(select(Order.id, Sale.id.label("sale_id"), Sale.eventId).join(Sale, Sale.id == Order.saleId).where(criterion)).first()
    if identity is None:
        raise _missing()
    event = Event.get(identity.eventId, includeDeleted=True, for_update=True, db_sess=session)
    sale = Sale.get(identity.sale_id, for_update=True, db_sess=session)
    order = Order.get(identity.id, for_update=True, db_sess=session)
    if event is None or sale is None or order is None:
        raise _missing()
    return order, event


def _attempts(order: Order, session: Session) -> list[PaymentAttempt]:
    return PaymentAttempt.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(PaymentAttempt.id).all()


def _profile(gateway: PaymentGateway) -> bytes:
    if gateway.testing_only and not current_app.testing:
        raise PublicError("Тестовая оплата недоступна", code="payment_unavailable", status=503)
    fingerprint = gateway.fingerprint
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise PublicError("Онлайн-оплата не настроена", code="payment_unavailable", status=503)
    return bytes.fromhex(fingerprint)


def _authenticate(order: Order, token_hash: bytes, now: datetime) -> None:
    if not hmac.compare_digest(order.accessTokenHash, token_hash) or order.accessExpiresAt <= now:
        raise _missing()


def _request(order: Order, merchant_id: str, session: Session) -> RegistrationIntent:
    items = OrderItem.query(for_update=True, db_sess=session).filter_by(orderId=order.id).order_by(OrderItem.position).all()
    basket: list[BasketItem] = []
    for item in items:
        name = f"Билет {item.typeName} {item.eventDate.isoformat()}"
        # Existing catalogue names can contain controls; keep their snapshot but
        # normalize the bank's display label without changing its stable item ID.
        name = " ".join("".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in name).split())
        basket.append(BasketItem(str(item.position), str(item.id), name, item.finalPrice * 100))
    return RegistrationIntent(
        merchant_id,
        order.total * 100,
        order.currency,
        order.createdAt,
        order.expiresAt,
        order.buyerEmail,
        tuple(basket),
    )


def _lookup(attempt: PaymentAttempt) -> PaymentLookup:
    return PaymentLookup(attempt.merchantOrderId, attempt.bankOrderId, attempt.expectedAmountKopecks, attempt.currency)


def _bank_identity_conflict(error: IntegrityError) -> bool:
    # Inspect only the named bank-ID constraint, never return raw SQL/provider text.
    return error.orig is not None and "bankOrderId" in str(error.orig)


def _view(order: Order, attempt: PaymentAttempt | None, gateway: PaymentGateway, now: datetime) -> PaymentData:
    url = None
    if (
        attempt is not None
        and attempt.paymentUrl is not None
        and attempt.bankOrderId is not None
        and len(attempt.paymentUrl) <= PAYMENT_URL_MAX_LENGTH
        and order.reservationState == ReservationState.held
        and order.paidAt is None
        and order.expiresAt > now
        and attempt.state in (PaymentState.registering, PaymentState.pending, PaymentState.unknown)
        and attempt.gatewayFingerprint is not None
        and hmac.compare_digest(attempt.gatewayFingerprint, _profile(gateway))
        and gateway.validate_payment_url(attempt.paymentUrl, attempt.bankOrderId)
    ):
        url = attempt.paymentUrl
    return {
        "orderRef": order.publicRef,
        "paymentState": order.paymentState.value,
        "reservationState": order.reservationState.value,
        "expiresAt": order.expiresAt.isoformat(timespec="seconds") + "Z",
        "paymentUrl": url,
        "attentionCode": order.attentionCode,
    }


def _attention(order: Order, attempt: PaymentAttempt, code: str, now: datetime, session: Session) -> None:
    previous = order.paymentState
    old_reason = order.attentionCode
    if order.issuedAt is None:
        attempt.state, attempt.activeSlot = PaymentState.manual_review, 1
        order.paymentState = PaymentState.manual_review
        if order.paidAt is not None:
            order.fulfillmentState = FulfillmentState.manual_review
    order.attentionCode = code
    attempt.errorCode = code
    if previous != order.paymentState or old_reason != code:
        Log.updated(
            order,
            None,
            changes=[
                ("paymentState", previous, order.paymentState),
                ("attentionCode", old_reason, code),
                ("source", None, "payment_processing"),
            ],
            now=now,
            commit=False,
            db_sess=session,
        )


def _release(order: Order, attempt: PaymentAttempt, event: Event, source: str, now: datetime, session: Session) -> None:
    previous_payment, previous_hold = order.paymentState, order.reservationState
    attempt.state, attempt.activeSlot, attempt.checkedAt = PaymentState.closed, None, now
    attempt.errorCode = None if source == "bank_closed" else "payment_never_dispatched"
    order.paymentState, order.reservationState = PaymentState.closed, ReservationState.released
    if order.fulfillmentState != FulfillmentState.manual_review:
        order.attentionCode = None
    Log.updated(
        order,
        None,
        changes=[
            ("paymentState", previous_payment, order.paymentState),
            ("reservationState", previous_hold, order.reservationState),
            ("source", None, source),
        ],
        now=now,
        commit=False,
        db_sess=session,
    )
    queue_catalog_update(event, now=now)


def _prepare_dispatch(order_id: int, gateway: PaymentGateway, now: datetime | None) -> _Dispatch | None:
    profile = _profile(gateway)

    def prepare(session: Session) -> _Dispatch | None:
        order, event = _lock_order(session, order_id=order_id)
        attempts = _attempts(order, session)
        if len(attempts) != 1:
            return None
        attempt = attempts[0]
        if attempt.dispatchedAt is not None or order.paidAt is not None or order.reservationState != ReservationState.held:
            return None
        instant = _now(now)
        if attempt.paidAmountKopecks or attempt.refundedAmountKopecks:
            _attention(order, attempt, "payment_facts_inconsistent", instant, session)
            return None
        if order.expiresAt <= instant and attempt.startRequestId is not None and attempt.gatewayFingerprint is not None:
            attempt.errorCode = "payment_never_dispatched"
            _release(order, attempt, event, "payment_never_dispatched", instant, session)
            return None
        if attempt.gatewayFingerprint != profile or attempt.startRequestId is None:
            _attention(order, attempt, "payment_profile_changed", instant, session)
            return None
        intent = _request(order, attempt.merchantOrderId, session)
        gateway.validate_registration(intent)
        instant = _now(now)
        if order.expiresAt <= instant:
            attempt.errorCode = "payment_never_dispatched"
            _release(order, attempt, event, "payment_never_dispatched", instant, session)
            return None
        # This monotonic fact must be acknowledged by COMMIT before register().
        attempt.dispatchedAt = instant.replace(microsecond=0)
        return _Dispatch(order.id, attempt.id, intent)

    try:
        return retry_sales_transaction(prepare)
    except DBAPIError as error:
        if not error.connection_invalidated:
            raise
        # Even if COMMIT succeeded, this caller never sends after a lost ACK.
        return None


def _registration_result(plan: _Dispatch, result: Registration, gateway: PaymentGateway, now: datetime | None) -> None:
    def apply(session: Session) -> None:
        order, _event = _lock_order(session, order_id=plan.order_id)
        attempt = PaymentAttempt.get(plan.attempt_id, for_update=True, db_sess=session)
        if attempt is None or attempt.orderId != order.id:
            raise _missing()
        instant = _now(now)
        if (
            not isinstance(result, Registration)
            or result.merchant_order_id != attempt.merchantOrderId
            or not valid_bank_id(result.bank_order_id)
            or attempt.bankOrderId not in (None, result.bank_order_id)
            or not isinstance(result.payment_url, str)
            or not 1 <= len(result.payment_url) <= PAYMENT_URL_MAX_LENGTH
            or not gateway.validate_payment_url(result.payment_url, result.bank_order_id)
        ):
            _attention(order, attempt, "payment_registration_mismatch", instant, session)
            return
        attempt.bankOrderId, attempt.paymentUrl = result.bank_order_id, result.payment_url
        attempt.checkedAt = instant
        if order.paidAt is None and attempt.state in (PaymentState.registering, PaymentState.unknown):
            attempt.state = order.paymentState = PaymentState.pending

    try:
        retry_sales_transaction(apply)
    except IntegrityError as error:
        if not _bank_identity_conflict(error):
            raise
        _gateway_error(plan.order_id, "payment_bank_identity_conflict", now)


def _gateway_error(order_id: int, code: str, now: datetime | None) -> None:
    def record(session: Session) -> None:
        order, _event = _lock_order(session, order_id=order_id)
        attempts = _attempts(order, session)
        if len(attempts) != 1:
            return
        attempt = attempts[0]
        attempt.checkedAt, attempt.errorCode = _now(now), code
        if code in ("bank_invalid_response", "payment_bank_identity_conflict"):
            _attention(order, attempt, code, _now(now), session)
            return
        if order.paidAt is None and attempt.state not in (PaymentState.closed, PaymentState.manual_review):
            attempt.state = order.paymentState = PaymentState.unknown

    retry_sales_transaction(record)


def _dispatch(order_id: int, gateway: PaymentGateway, now: datetime | None) -> bool:
    plan = _prepare_dispatch(order_id, gateway, now)
    if plan is None:
        return False
    try:
        result = gateway.register(plan.intent)
    except GatewayError as error:
        _gateway_error(order_id, error.code, now)
    else:
        _registration_result(plan, result, gateway, now)
    return True


def _read_view(order_id: int, token_hash: bytes, gateway: PaymentGateway, now: datetime | None) -> PaymentData:
    def read(session: Session) -> PaymentData:
        order, _event = _lock_order(session, order_id=order_id)
        attempts = _attempts(order, session)
        instant = _now(now)
        _authenticate(order, token_hash, instant)
        return _view(order, attempts[0] if len(attempts) == 1 else None, gateway, instant)

    return retry_sales_transaction(read)


def start_order_payment(
    order_ref: str,
    access_token: str,
    request_id: str,
    *,
    gateway: PaymentGateway,
    now: datetime | None = None,
) -> PaymentData:
    """Commit one intent and one dispatch marker before any mutating bank request."""
    token_hash = hash_order_access_token(access_token)
    try:
        if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise PublicError("Некорректный ключ оплаты", code="invalid_payment_input") from None
    profile = _profile(gateway)
    merchant_id = uuid4().hex

    def create(session: Session) -> int:
        order, _event = _lock_order(session, order_ref=order_ref)
        attempts = _attempts(order, session)
        _authenticate(order, token_hash, _now(now))
        if attempts:
            if len(attempts) != 1 or attempts[0].startRequestId != request_id:
                raise PublicError("Оплата заказа уже начата", code="payment_already_started", status=409)
            BackgroundJob.enqueue(JobKind.reconcile_payment, order.id, now=_now(now), preserve_retry=True, db_sess=session)
            return order.id
        intent = _request(order, merchant_id, session)
        instant = _now(now)
        if order.reservationState != ReservationState.held or order.paidAt is not None or order.expiresAt <= instant:
            raise PublicError("Срок бронирования истёк", code="order_expired", status=409)
        gateway.validate_registration(intent)
        session.add(
            PaymentAttempt(
                orderId=order.id,
                number=1,
                merchantOrderId=merchant_id,
                expectedAmountKopecks=order.total * 100,
                createdAt=instant.replace(microsecond=0),
                startRequestId=request_id,
                gatewayFingerprint=profile,
            )
        )
        order.paymentState = PaymentState.registering
        BackgroundJob.enqueue(JobKind.reconcile_payment, order.id, now=instant, db_sess=session)
        return order.id

    def recover(session: Session) -> int:
        order, _event = _lock_order(session, order_ref=order_ref)
        attempts = _attempts(order, session)
        _authenticate(order, token_hash, _now(now))
        if len(attempts) == 1 and attempts[0].startRequestId == request_id:
            return order.id
        raise PublicError("Повторите тот же запрос оплаты", code="payment_retry_required", status=503)

    try:
        try:
            order_id = retry_sales_transaction(create)
        except DBAPIError as error:
            if not error.connection_invalidated:
                raise
            order_id = retry_sales_transaction(recover)
        _dispatch(order_id, gateway, now)
    except GatewayError:
        raise PublicError("Онлайн-оплата временно недоступна", code="payment_unavailable", status=503) from None
    except DBAPIError as error:
        if not error.connection_invalidated:
            raise
        raise PublicError("Результат оплаты уточняется. Повторите тот же запрос", code="payment_retry_required", status=503) from None
    return _read_view(order_id, token_hash, gateway, now)


def _observation_valid(observation: PaymentObservation) -> bool:
    return (
        isinstance(observation, PaymentObservation)
        and valid_merchant_id(observation.merchant_order_id)
        and valid_bank_id(observation.bank_order_id)
        and isinstance(observation.state, GatewayState)
        and valid_amount(observation.amount_kopecks, minimum=100)
        and valid_amount(observation.paid_amount_kopecks)
        and valid_amount(observation.refunded_amount_kopecks)
        and observation.refunded_amount_kopecks <= observation.paid_amount_kopecks <= observation.amount_kopecks
    )


def _apply_observation(order_id: int, observation: PaymentObservation, gateway: PaymentGateway, now: datetime | None) -> bool:
    profile = _profile(gateway)

    def apply(session: Session) -> bool:
        order, event = _lock_order(session, order_id=order_id)
        attempts = _attempts(order, session)
        if len(attempts) != 1:
            return False
        attempt = attempts[0]
        instant = _now(now)
        if attempt.gatewayFingerprint != profile:
            _attention(order, attempt, "payment_profile_changed", instant, session)
            return False
        if (
            not _observation_valid(observation)
            or observation.merchant_order_id != attempt.merchantOrderId
            or attempt.bankOrderId not in (None, observation.bank_order_id)
            or observation.amount_kopecks != attempt.expectedAmountKopecks
            or observation.currency != attempt.currency
            or attempt.expectedAmountKopecks != order.total * 100
            or attempt.currency != order.currency
        ):
            _attention(order, attempt, "payment_observation_mismatch", instant, session)
            return False
        attempt.bankOrderId = observation.bank_order_id
        old_paid, old_refunded = attempt.paidAmountKopecks, attempt.refundedAmountKopecks
        stale = observation.paid_amount_kopecks < old_paid or observation.refunded_amount_kopecks < old_refunded
        attempt.paidAmountKopecks = max(old_paid, observation.paid_amount_kopecks)
        attempt.refundedAmountKopecks = max(old_refunded, observation.refunded_amount_kopecks)
        attempt.checkedAt = instant
        full = attempt.paidAmountKopecks == attempt.expectedAmountKopecks
        first_full = full and order.paidAt is None
        if first_full:
            order.paidAt = instant.replace(microsecond=0)
        money_changes = []
        if attempt.paidAmountKopecks != old_paid and not first_full:
            money_changes.append(("paidAmountKopecks", old_paid, attempt.paidAmountKopecks))
        if attempt.refundedAmountKopecks != old_refunded:
            money_changes.append(("refundedAmountKopecks", old_refunded, attempt.refundedAmountKopecks))
        if money_changes:
            Log.updated(attempt, None, changes=[*money_changes, ("source", None, "bank_status")], now=instant, commit=False, db_sess=session)

        if order.reservationState == ReservationState.released and attempt.paidAmountKopecks:
            order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, attempt, "payment_after_release", instant, session)
            return full
        if attempt.refundedAmountKopecks:
            if order.issuedAt is None:
                order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, attempt, "payment_refunded", instant, session)
            return full
        if observation.state == GatewayState.unknown and not stale:
            if attempt.paidAmountKopecks and order.issuedAt is None:
                order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, attempt, "payment_state_unverified", instant, session)
            return False
        if full and (observation.state == GatewayState.paid or stale and order.paidAt is not None):
            attempt.state, attempt.activeSlot = PaymentState.paid, None
            order.paymentState = PaymentState.paid
            attempt.errorCode = None
            if order.fulfillmentState == FulfillmentState.pending and order.reservationState == ReservationState.held:
                order.attentionCode = None
                BackgroundJob.enqueue(JobKind.issue_order, order.id, now=instant, preserve_retry=not first_full, db_sess=session)
            return True
        if order.paidAt is not None and first_full:
            if order.issuedAt is None:
                order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, attempt, "payment_state_unverified", instant, session)
            return False
        if order.paidAt is not None:
            # A stale unpaid response cannot erase a confirmed full deposit.
            return attempt.state == PaymentState.paid
        if observation.state == GatewayState.closed and not attempt.paidAmountKopecks:
            if order.reservationState == ReservationState.held:
                _release(order, attempt, event, "bank_closed", instant, session)
            return True
        if attempt.paidAmountKopecks:
            order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, attempt, "payment_partial", instant, session)
            return False
        if order.reservationState == ReservationState.released:
            return True
        if observation.state == GatewayState.paid:
            _attention(order, attempt, "payment_amount_unverified", instant, session)
            return False
        previous_payment, previous_reason = order.paymentState, order.attentionCode
        attempt.state = order.paymentState = PaymentState.pending
        attempt.errorCode = None
        if order.fulfillmentState != FulfillmentState.manual_review:
            order.attentionCode = None
        if previous_payment == PaymentState.manual_review:
            Log.updated(
                order,
                None,
                changes=[
                    ("paymentState", previous_payment, order.paymentState),
                    ("attentionCode", previous_reason, order.attentionCode),
                    ("source", None, "bank_status"),
                ],
                now=instant,
                commit=False,
                db_sess=session,
            )
        return False

    for acknowledgement in range(2):
        try:
            return retry_sales_transaction(apply)
        except IntegrityError as error:
            if not _bank_identity_conflict(error):
                raise
            _gateway_error(order_id, "payment_bank_identity_conflict", now)
            return False
        except DBAPIError as error:
            if not error.connection_invalidated or acknowledgement:
                raise
            # Reapply only normalized DB facts, never another bank request.
    raise RuntimeError("Unreachable payment acknowledgement recovery")


def reconcile_order_payment(order_id: int, *, gateway: PaymentGateway, now: datetime | None = None) -> bool:
    """Resolve the same bank operation; True means no automatic retry is needed now."""
    profile = _profile(gateway)
    try:
        _dispatch(order_id, gateway, now)
    except GatewayError as error:
        _gateway_error(order_id, error.code, now)
        return False

    def lookup(session: Session) -> PaymentLookup | None:
        order, _event = _lock_order(session, order_id=order_id)
        attempts = _attempts(order, session)
        if len(attempts) != 1:
            return None
        attempt = attempts[0]
        if attempt.gatewayFingerprint != profile or attempt.startRequestId is None:
            _attention(order, attempt, "payment_profile_changed", _now(now), session)
            return None
        if attempt.dispatchedAt is None:
            return None
        return _lookup(attempt)

    request = retry_sales_transaction(lookup)
    if request is None:
        with db_session.create_session() as session:
            order = Order.get(order_id, db_sess=session)
            return order is None or order.paymentState in (PaymentState.paid, PaymentState.closed)
    try:
        observation = gateway.status(request)
    except GatewayError as error:
        _gateway_error(order_id, error.code, now)
        return False
    return _apply_observation(order_id, observation, gateway, now)


def signal_payment(bank_order_id: str, *, now: datetime | None = None) -> bool:
    """Persist an untrusted known-operation hint; never accept payment facts from it."""
    if not valid_bank_id(bank_order_id):
        return False

    def signal(session: Session) -> bool:
        order_id = session.execute(select(PaymentAttempt.orderId).where(PaymentAttempt.bankOrderId == bank_order_id)).scalar_one_or_none()
        if order_id is None:
            return False
        BackgroundJob.enqueue(JobKind.reconcile_payment, order_id, now=_now(now), preserve_retry=True, db_sess=session)
        return True

    return retry_sales_transaction(signal)
