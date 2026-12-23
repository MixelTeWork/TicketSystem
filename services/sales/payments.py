from __future__ import annotations

import hmac
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TypedDict, cast
from uuid import UUID, uuid4

from bafser import Log, PublicError, db_session, get_datetime_utc
from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session
from typing_extensions import NotRequired

from data.event import Event
from data.sales.jobs import BackgroundJob, JobKind, JobState
from data.sales.order import Order
from data.sales.payment import PaymentAttempt
from data.sales.states import FulfillmentState, PaymentState, ReservationState
from services.sales.access import hash_order_access_token, matches_order_token
from services.sales.contracts import OrderStatusData
from services.sales.gateway import (
    PAYMENT_URL_MAX_LENGTH,
    BasketItem,
    GatewayError,
    GatewayState,
    ObservationReason,
    PaymentGateway,
    PaymentLookup,
    PaymentObservation,
    Registration,
    RegistrationIntent,
    valid_amount,
    valid_bank_id,
    valid_merchant_id,
)
from services.sales.http import check_order_payment_lookup_rate, check_order_payment_status_rate
from services.sales.orders import (
    LockedOrder,
    current_payment,
    is_lock_conflict,
    lock_order,
    lock_order_items,
    lock_payment_attempts,
    release_order_hold,
    retry_sales_transaction,
)
from utils.dates import as_utc_naive


class PaymentData(TypedDict):
    orderRef: str
    paymentState: str
    reservationState: str
    expiresAt: str
    paymentUrl: str | None
    attentionCode: str | None
    retryAttempt: NotRequired[int]


class ReconcileStatus(str, Enum):
    paid = "paid"
    refunded = "refunded"
    closed = "closed"
    pending = "pending"
    manual_review = "manual_review"
    not_found = "not_found"
    not_started = "not_started"


@dataclass(frozen=True)
class ReconcileResult:
    status: ReconcileStatus
    payment_state: str | None = None
    reservation_state: str | None = None
    fulfillment_state: str | None = None
    reason: str | None = None

    @property
    def reconciliation_done(self) -> bool:
        return self.status != ReconcileStatus.pending

    def __bool__(self) -> bool:
        raise TypeError("Use ReconcileResult.status or reconciliation_done explicitly")


@dataclass(frozen=True)
class _Dispatch:
    order_id: int
    attempt_id: int
    intent: RegistrationIntent


@dataclass(frozen=True)
class _FormCheck:
    merchant_id: str
    version: int | None = None  # An initial registration is bound to the returned operation, without a prior lookup.


@dataclass(frozen=True)
class _ReviewConfirmation:
    merchant_order_id: str
    attempt_id: int
    observation_version: int
    attention_code: str | None
    operator: str
    reference: str


_RESOLVABLE_ATTENTION = frozenset(
    (
        "bank_invalid_response",
        "payment_observation_mismatch",
        "payment_profile_changed",
        "payment_registration_mismatch",
        "payment_bank_identity_conflict",
        "payment_facts_inconsistent",
        "payment_state_unverified",
        "payment_inconsistent_status",
        "payment_unsupported_status",
        "payment_authorization_reversed",
        "payment_partial",
        "payment_partial_payment",
        "payment_amount_unverified",
    )
)


def get_sales_gateway() -> PaymentGateway:
    """Only deployment-owned code can supply a gateway; requests cannot choose it."""
    gateway = current_app.extensions.get("sales_gateway")
    if gateway is None or getattr(gateway, "testing_only", True) and not current_app.testing:
        raise PublicError("Онлайн-оплата не настроена", code="payment_unavailable", status=503)
    return cast(PaymentGateway, gateway)


def start_order_payment(
    order_ref: str,
    access_token: str,
    request_id: str,
    *,
    gateway: PaymentGateway,
    now: datetime | None = None,
    resume: bool = False,
    retry_attempt: int = 0,
) -> PaymentData:
    """Commit one intent and one dispatch marker before any mutating bank request."""
    token_hash = hash_order_access_token(access_token)
    try:
        if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise PublicError("Некорректный ключ оплаты", code="invalid_payment_input") from None
    if type(retry_attempt) is not int or not 0 <= retry_attempt < 2**31 or retry_attempt and not resume:
        raise PublicError("Некорректный номер попытки оплаты", code="invalid_payment_input")
    profile = _profile(gateway)
    merchant_id = uuid4().hex

    def create(session: Session) -> int:
        order = _require_order(session, order_ref=order_ref).order
        attempts = lock_payment_attempts(order, session)
        _authenticate(order, token_hash, _now(now))
        if attempts:
            # The browser keeps the original checkout key across bank registrations.
            if attempts[0].startRequestId != request_id:
                raise PublicError("Оплата заказа уже начата", code="payment_already_started", status=409)
            BackgroundJob.enqueue(JobKind.reconcile_payment, order.id, now=_now(now), preserve_retry=True, db_sess=session)
            return order.id
        if retry_attempt:
            raise PublicError("Оплата ещё не начиналась", code="invalid_payment_input")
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
        order = _require_order(session, order_ref=order_ref).order
        attempts = lock_payment_attempts(order, session)
        _authenticate(order, token_hash, _now(now))
        if attempts and attempts[0].startRequestId == request_id:
            return order.id
        raise PublicError("Повторите тот же запрос оплаты", code="payment_retry_required", status=503)

    try:
        try:
            order_id = retry_sales_transaction(create)
        except DBAPIError as error:
            if not _recoverable_acknowledgement(error):
                raise
            order_id = retry_sales_transaction(recover)
        registration = None if retry_attempt else _dispatch(order_id, gateway, now)
        result = _read_view(order_id, token_hash, gateway, now, registration)
        if registration is None and resume and result["reservationState"] == "held" and result["paymentState"] in (
            "pending", "unknown", "registering",
        ):
            check_order_payment_lookup_rate(order_id, now=now, retry=bool(retry_attempt))
            check = _sync_attempts(order_id, gateway, now, retry_attempt=retry_attempt)
            if retry_attempt and check is None:
                check = _dispatch(order_id, gateway, now, successor_of=retry_attempt)
            result = _read_view(order_id, token_hash, gateway, now, check)
    except GatewayError as error:
        logging.warning("sales_bank_error operation=prepare code=%s detail=%s", error.code, error.detail)
        raise PublicError("Онлайн-оплата временно недоступна", code="payment_unavailable", status=503) from None
    except DBAPIError as error:
        if not _recoverable_acknowledgement(error):
            raise
        raise PublicError("Результат оплаты уточняется. Повторите тот же запрос", code="payment_retry_required", status=503) from None
    return result


def reconcile_order_payment(
    order_id: int, *, gateway: PaymentGateway, now: datetime | None = None, allow_registration: bool = True,
) -> ReconcileResult:
    """Resolve the same bank operation and report facts separately from retry policy."""
    if type(order_id) is not int or order_id < 1:
        return ReconcileResult(ReconcileStatus.not_found)
    try:
        if allow_registration:
            _dispatch(order_id, gateway, now)
        _sync_attempts(order_id, gateway, now)
    except PublicError as error:
        if error.status != 404:
            raise
        return ReconcileResult(ReconcileStatus.not_found)
    except GatewayError as error:
        _gateway_error(order_id, error, now, operation="prepare")
    return _reconciliation_result(order_id)


def _sync_attempts(order_id: int, gateway: PaymentGateway, now: datetime | None, *, retry_attempt: int = 0) -> _FormCheck | None:
    profile = _profile(gateway)

    def lookup(session: Session) -> list[tuple[PaymentLookup, int]]:
        order = _require_order(session, order_id=order_id).order
        attempts = lock_payment_attempts(order, session)
        if not attempts:
            return []
        attempt = attempts[-1]
        if any(item.gatewayFingerprint != profile for item in attempts):
            _attention(order, attempt, "payment_profile_changed", _now(now), session)
            return []
        if retry_attempt and (
            current_payment(attempts) is None or attempt.number != retry_attempt or not _can_retry(order, attempt, _now(now))
        ):
            return []
        # A conflicting history blocks issuance but never hides the money on either registration.
        return [
            (_lookup(item), item.observationVersion) for item in attempts
            if item.dispatchedAt is not None and (item is attempt or item.checkedAt is None or item.paidAmountKopecks or item.disputed)
        ]

    requests = retry_sales_transaction(lookup)
    check = None
    for request, version in requests:
        started = _now(now)
        try:
            observation = gateway.status(request)
        except GatewayError as error:
            _gateway_error(order_id, error, now, merchant_id=request.merchant_order_id)
            continue
        check = _apply_observation(
            order_id, observation, gateway, now, merchant_id=request.merchant_order_id, lookup_started=started,
            lookup_version=version, replace_number=retry_attempt if len(requests) == 1 else 0,
        )
    return check


def check_order_payment(
    order_ref: str, access_token: str, *, gateway: PaymentGateway, now: datetime | None = None,
) -> OrderStatusData:
    """Check existing attempts only. Neither a return URL nor a refresh may open a payment."""
    with db_session.create_session() as session:
        order = Order.query(db_sess=session).filter_by(publicRef=order_ref).first()
        if order is None:
            raise PublicError("Заказ не найден", code="order_not_found", status=404)
        instant = _now(now)
        _authenticate(order, hash_order_access_token(access_token), instant)
        if order.reservationState != ReservationState.held or order.paidAt is not None or order.paymentState == PaymentState.not_started:
            return order.get_status_data()
        order_id = order.id
    check_order_payment_status_rate(order_id, now=now)
    check = _sync_attempts(order_id, gateway, now)

    def read(session: Session) -> OrderStatusData:
        order = _require_order(session, order_id=order_id).order
        attempt = _checked_attempt(order, session, check)
        instant = _now(now)
        _authenticate(order, hash_order_access_token(access_token), instant)
        status = order.get_status_data()
        if attempt is not None and _can_retry(order, attempt, instant):
            status["retryAttempt"] = attempt.number
        return status

    return retry_sales_transaction(read)


def confirm_unpaid_closure(
    order_id: int,
    *,
    merchant_order_id: str,
    operator: str,
    evidence_type: str,
    evidence_reference: str,
    now: datetime | None = None,
) -> ReconcileResult:
    """Apply an operator's bank-confirmed closure; a timeout/not-found is not evidence.

    The original merchant order must be permanently unpayable, including an
    in-flight authorization. The operator records the bank's confirmation ID;
    this command neither cancels a bank operation nor declares a payment paid.
    """
    if (
        type(order_id) is not int
        or order_id < 1
        or not valid_merchant_id(merchant_order_id)
        or evidence_type not in ("bank_closed", "registration_absent")
        or any(
            not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum or not value.isprintable()
            for value, maximum in ((operator, 128), (evidence_reference, 256))
        )
    ):
        raise PublicError("Укажите оператора и подтверждение окончательного закрытия заказа банком", code="invalid_closure_evidence")

    def close(session: Session) -> None:
        locked = _require_order(session, order_id=order_id)
        order, event = locked.order, locked.event
        attempts = lock_payment_attempts(order, session)
        attempt = current_payment(attempts)
        if attempt is None or attempt.merchantOrderId != merchant_order_id:
            raise PublicError("Платёжная попытка не соответствует подтверждению банка", code="closure_attempt_mismatch", status=409)
        if (
            order.paidAt is not None
            or order.issuedAt is not None
            or attempt.paidAmountKopecks
            or attempt.refundedAmountKopecks
            or attempt.disputed
            or evidence_type == "registration_absent"
            and attempt.bankOrderId is not None
        ):
            raise PublicError("Денежные факты не позволяют снять бронь этой операцией", code="closure_financial_facts", status=409)
        if order.reservationState == ReservationState.released and attempt.state == PaymentState.closed:
            return
        instant = _now(now)
        if order.reservationState != ReservationState.held or order.expiresAt > instant:
            raise PublicError("Можно закрыть только истёкшую удерживаемую бронь", code="closure_order_not_expired", status=409)
        _release(
            order,
            attempt,
            event,
            "operator_bank_confirmation",
            instant,
            session,
            evidence=(operator.strip(), evidence_type, evidence_reference.strip()),
        )

    retry_sales_transaction(close)
    return _reconciliation_result(order_id)


def resolve_payment_review(
    order_id: int,
    *,
    merchant_order_id: str,
    operator: str,
    evidence_reference: str,
    gateway: PaymentGateway,
    now: datetime | None = None,
) -> ReconcileResult:
    """Explicitly resume only a repairable payment review after a fresh bank read."""
    if (
        type(order_id) is not int
        or order_id < 1
        or not valid_merchant_id(merchant_order_id)
        or any(
            not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum or not value.isprintable()
            for value, maximum in ((operator, 128), (evidence_reference, 256))
        )
    ):
        raise PublicError("Укажите исходный номер платежа, оператора и основание проверки", code="invalid_review_evidence")
    profile = _profile(gateway)

    def prepare(session: Session) -> tuple[PaymentLookup, _ReviewConfirmation] | None:
        order = _require_order(session, order_id=order_id).order
        attempts = lock_payment_attempts(order, session)
        attempt = current_payment(attempts)
        if attempt is None or attempt.merchantOrderId != merchant_order_id:
            raise PublicError("Платёжная попытка не соответствует проверяемому заказу", code="review_attempt_mismatch", status=409)
        if order.attentionCode is None and order.paymentState == PaymentState.paid:
            return None
        if attempt.gatewayFingerprint != profile:
            raise PublicError("Для повторной сверки нужен исходный профиль Альфа-Банка", code="payment_profile_changed", status=409)
        if not can_resolve_payment_review(order, attempt):
            raise PublicError("Этот случай нельзя разрешить повторным подтверждением оплаты", code="review_not_resolvable", status=409)
        return _lookup(attempt), _ReviewConfirmation(
            merchant_order_id,
            attempt.id,
            attempt.observationVersion,
            order.attentionCode,
            operator.strip(),
            evidence_reference.strip(),
        )

    plan = retry_sales_transaction(prepare)
    if plan is not None:
        request, confirmation = plan
        try:
            observation = gateway.status(request)
        except GatewayError as error:
            _gateway_error(order_id, error, now, merchant_id=request.merchant_order_id)
        else:
            _apply_observation(order_id, observation, gateway, now, merchant_id=request.merchant_order_id, confirmation=confirmation)
    return _reconciliation_result(order_id)


def can_resolve_payment_review(order: Order, attempt: PaymentAttempt) -> bool:
    return (
        order.attentionCode in _RESOLVABLE_ATTENTION
        and attempt.dispatchedAt is not None
        and not attempt.refundedAmountKopecks
        and not attempt.disputed
        and order.reservationState != ReservationState.released
    )


def signal_payment(bank_order_id: str, *, now: datetime | None = None) -> bool:
    """Persist an untrusted known-operation hint; never accept payment facts from it."""
    if not valid_bank_id(bank_order_id):
        return False

    def signal(session: Session) -> tuple[int, int, int, str] | None:
        match = session.execute(
            select(PaymentAttempt.orderId, PaymentAttempt.number).where(PaymentAttempt.bankOrderId == bank_order_id)
        ).one_or_none()
        if match is None:
            return None
        order_id, number = match
        order = _require_order(session, order_id=order_id).order
        attempts = lock_payment_attempts(order, session)
        for item in attempts:
            if item.bankOrderId == bank_order_id:
                # Invalidate outstanding lookups, including a replacement about to commit.
                item.observationVersion += 1
                if item is not attempts[-1]:
                    item.checkedAt = None
        job = BackgroundJob.enqueue(JobKind.reconcile_payment, order_id, now=_now(now), preserve_retry=True, db_sess=session)
        if (
            job.state == JobState.failed and job.lastErrorCode == "payment_refunded"
            and order.attentionCode == "payment_refunded" and order.fulfillmentState == FulfillmentState.issued
        ):
            # Older workers classified a confirmed post-issue refund as a failed lookup.
            # Only that obsolete failure can be rearmed by a callback. Keep genuine failures fenced.
            BackgroundJob.enqueue(JobKind.reconcile_payment, order_id, now=_now(now), db_sess=session)
            session.refresh(job, ["state"])
        return order_id, number, job.id, job.state.value

    result = retry_sales_transaction(signal)
    if result is None:
        logging.info("sales_bank_notification order_id=unknown")
        return False
    logging.info("sales_bank_notification order_id=%s attempt=%s job_id=%s state=%s", *result)
    return True


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(value if value is not None else get_datetime_utc())


def _missing() -> PublicError:
    return PublicError("Заказ не найден", code="sales_not_found", status=404)


def _require_order(session: Session, *, order_id: int | None = None, order_ref: str | None = None) -> LockedOrder:
    locked = lock_order(session, order_id=order_id, order_ref=order_ref)
    if locked is None:
        raise _missing()
    return locked


def _profile(gateway: PaymentGateway) -> bytes:
    if gateway.testing_only and not current_app.testing:
        raise PublicError("Тестовая оплата недоступна", code="payment_unavailable", status=503)
    fingerprint = gateway.fingerprint
    if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise PublicError("Онлайн-оплата не настроена", code="payment_unavailable", status=503)
    return bytes.fromhex(fingerprint)


def _authenticate(order: Order, token_hash: bytes, now: datetime) -> None:
    if not matches_order_token(order, token_hash) or order.accessExpiresAt <= now:
        raise _missing()


def _request(order: Order, merchant_id: str, session: Session) -> RegistrationIntent:
    items = lock_order_items(order, session)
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
        order.publicRef,
    )


def _lookup(attempt: PaymentAttempt) -> PaymentLookup:
    return PaymentLookup(attempt.merchantOrderId, attempt.bankOrderId, attempt.expectedAmountKopecks, attempt.currency)


def _bank_identity_conflict(error: IntegrityError) -> bool:
    # Inspect only the named bank-ID constraint, never return raw SQL/provider text.
    return error.orig is not None and "bankOrderId" in str(error.orig)


def _recoverable_acknowledgement(error: DBAPIError) -> bool:
    """A hint for these idempotent commands, never proof that COMMIT was rejected."""
    return error.connection_invalidated or is_lock_conflict(error)


def _can_retry(order: Order, attempt: PaymentAttempt, now: datetime) -> bool:
    return (
        order.reservationState == ReservationState.held and order.expiresAt > now
        and order.paymentState == PaymentState.pending and order.paidAt is None and order.attentionCode is None
        and order.fulfillmentState == FulfillmentState.pending and attempt.state == PaymentState.pending
        and attempt.observationState == GatewayState.declined.value and attempt.errorCode is None
        and attempt.observationReason is None
        and attempt.bankOrderId is not None and not attempt.paidAmountKopecks and not attempt.refundedAmountKopecks
        and not attempt.disputed
    )


def _view(order: Order, attempt: PaymentAttempt | None, gateway: PaymentGateway, now: datetime, *, verify_resume: bool = False) -> PaymentData:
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
        and (not verify_resume or (
            attempt.errorCode is None
            and attempt.observationState == GatewayState.pending.value
            and gateway.can_resume_payment(attempt.providerOrderStatus, attempt.providerActionCode, attempt.providerPaymentState)
        ))
        and hmac.compare_digest(attempt.gatewayFingerprint, _profile(gateway))
        and gateway.validate_payment_url(attempt.paymentUrl, attempt.bankOrderId)
    ):
        url = attempt.paymentUrl
    result: PaymentData = {
        "orderRef": order.publicRef,
        "paymentState": order.paymentState.value,
        "reservationState": order.reservationState.value,
        "expiresAt": order.expiresAt.isoformat(timespec="seconds") + "Z",
        "paymentUrl": url,
        "attentionCode": order.attentionCode,
    }
    if verify_resume and attempt and _can_retry(order, attempt, now):
        result["retryAttempt"] = attempt.number
    return result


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


def _release(
    order: Order,
    attempt: PaymentAttempt,
    event: Event,
    source: str,
    now: datetime,
    session: Session,
    *,
    evidence: tuple[str, str, str] | None = None,
) -> None:
    attempt.state, attempt.activeSlot, attempt.checkedAt = PaymentState.closed, None, now
    attempt.errorCode = "payment_never_dispatched" if source == "payment_never_dispatched" else None
    if order.fulfillmentState != FulfillmentState.manual_review:
        order.attentionCode = None
    audit_details: tuple[tuple[str, object, object], ...] = ()
    if evidence is not None:
        operator, evidence_type, reference = evidence
        audit_details = (("operator", None, operator), ("bankEvidenceType", None, evidence_type), ("bankEvidenceRef", None, reference))
    release_order_hold(order, event, source=source, now=now, session=session, audit_details=audit_details)


def _prepare_dispatch(order_id: int, gateway: PaymentGateway, now: datetime | None, successor_of: int) -> _Dispatch | None:
    profile = _profile(gateway)

    def prepare(session: Session) -> _Dispatch | None:
        locked = _require_order(session, order_id=order_id)
        order, event = locked.order, locked.event
        attempts = lock_payment_attempts(order, session)
        attempt = current_payment(attempts)
        if attempt is None or order.paymentState == PaymentState.manual_review or successor_of and attempt.number != successor_of + 1:
            return None
        if attempt.dispatchedAt is not None or order.paidAt is not None or order.reservationState != ReservationState.held:
            return None
        instant = _now(now)
        if attempt.paidAmountKopecks or attempt.refundedAmountKopecks:
            _attention(order, attempt, "payment_facts_inconsistent", instant, session)
            return None
        if order.expiresAt <= instant:
            _release(order, attempt, event, "payment_never_dispatched", instant, session)
            return None
        if attempt.gatewayFingerprint != profile:
            _attention(order, attempt, "payment_profile_changed", instant, session)
            return None
        intent = _request(order, attempt.merchantOrderId, session)
        gateway.validate_registration(intent)
        instant = _now(now)
        if order.expiresAt <= instant:
            _release(order, attempt, event, "payment_never_dispatched", instant, session)
            return None
        # This monotonic fact must be acknowledged by COMMIT before register().
        attempt.dispatchedAt = instant.replace(microsecond=0)
        return _Dispatch(order.id, attempt.id, intent)

    try:
        return retry_sales_transaction(prepare)
    except DBAPIError as error:
        if not _recoverable_acknowledgement(error):
            raise
        # Even if COMMIT succeeded, this caller never sends after a lost ACK.
        return None


def _registration_result(plan: _Dispatch, result: Registration, gateway: PaymentGateway, now: datetime | None) -> None:
    def apply(session: Session) -> str:
        order = _require_order(session, order_id=plan.order_id).order
        attempt = PaymentAttempt.get(plan.attempt_id, for_update=True, db_sess=session)
        if attempt is None or attempt.orderId != order.id:
            raise _missing()
        if attempt.state == PaymentState.closed:
            return "already_closed"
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
            return "payment_registration_mismatch"
        attempt.bankOrderId, attempt.paymentUrl = result.bank_order_id, result.payment_url
        attempt.checkedAt = instant
        if order.paidAt is None and attempt.state in (PaymentState.registering, PaymentState.unknown):
            attempt.state = order.paymentState = PaymentState.pending
        return "registered"

    for acknowledgement in range(2):
        try:
            outcome = retry_sales_transaction(apply)
            logging.info("sales_bank_registration order_id=%s attempt_id=%s result=%s", plan.order_id, plan.attempt_id, outcome)
            return
        except IntegrityError as error:
            if not _bank_identity_conflict(error):
                raise
            _gateway_error(plan.order_id, "payment_bank_identity_conflict", now, merchant_id=plan.intent.merchant_order_id, operation="register")
            return
        except DBAPIError as error:
            if not _recoverable_acknowledgement(error) or acknowledgement:
                raise
            # Persist the same returned Registration; never call register again.


def _gateway_error(
    order_id: int, error: GatewayError | str, now: datetime | None, *, merchant_id: str | None = None, operation: str = "status",
) -> None:
    code = error.code if isinstance(error, GatewayError) else error
    detail = error.detail if isinstance(error, GatewayError) else ""
    logging.warning("sales_bank_error order_id=%s operation=%s code=%s detail=%s", order_id, operation, code, detail or "-")

    def record(session: Session) -> None:
        order = _require_order(session, order_id=order_id).order
        attempts = lock_payment_attempts(order, session)
        for prior in attempts[:-1]:
            if prior.merchantOrderId == merchant_id:
                if prior.checkedAt is None:
                    prior.errorCode = code
                return
        if not attempts or merchant_id is not None and attempts[-1].merchantOrderId != merchant_id:
            return
        attempt = attempts[-1]
        if code in ("bank_invalid_response", "payment_bank_identity_conflict"):
            instant = _now(now)
            attempt.checkedAt = instant
            if order.attentionCode != "previous_payment_conflict":
                _attention(order, attempt, code, instant, session)
            return
        if current_payment(attempts) is None:
            return
        attempt.checkedAt, attempt.errorCode = _now(now), code
        if order.paidAt is None and attempt.state not in (PaymentState.closed, PaymentState.manual_review):
            attempt.state = order.paymentState = PaymentState.unknown

    retry_sales_transaction(record)


def _dispatch(order_id: int, gateway: PaymentGateway, now: datetime | None, *, successor_of: int = 0) -> _FormCheck | None:
    plan = _prepare_dispatch(order_id, gateway, now, successor_of)
    if plan is None:
        return None
    try:
        result = gateway.register(plan.intent)
    except GatewayError as error:
        _gateway_error(order_id, error, now, merchant_id=plan.intent.merchant_order_id, operation="register")
    else:
        _registration_result(plan, result, gateway, now)
    return _FormCheck(plan.intent.merchant_order_id)


def _checked_attempt(order: Order, session: Session, check: _FormCheck | None) -> PaymentAttempt | None:
    attempt = current_payment(lock_payment_attempts(order, session))
    if check is None or attempt is None or check.merchant_id != attempt.merchantOrderId:
        return None
    if check.version is not None and check.version != attempt.observationVersion:
        return None
    return attempt


def _read_view(order_id: int, token_hash: bytes, gateway: PaymentGateway, now: datetime | None, check: _FormCheck | None) -> PaymentData:
    def read(session: Session) -> PaymentData:
        order = _require_order(session, order_id=order_id).order
        attempt = _checked_attempt(order, session, check)
        instant = _now(now)
        _authenticate(order, token_hash, instant)
        return _view(order, attempt, gateway, instant, verify_resume=check is not None and check.version is not None)

    return retry_sales_transaction(read)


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
        and type(observation.disputed) is bool
        and (observation.uncertainty_reason is None or isinstance(observation.uncertainty_reason, ObservationReason))
        and (
            observation.provider_order_status is None
            or type(observation.provider_order_status) is int
            and 0 <= observation.provider_order_status <= 99
        )
        and (
            observation.provider_action_code is None
            or type(observation.provider_action_code) is int
            and -(2**31) <= observation.provider_action_code < 2**31
        )
        and (
            observation.provider_payment_state is None
            or isinstance(observation.provider_payment_state, str)
            and re.fullmatch(r"[A-Z0-9_]{1,32}", observation.provider_payment_state) is not None
        )
    )


def _record_observation(attempt: PaymentAttempt, observation: PaymentObservation, stale: bool, now: datetime, session: Session) -> None:
    """Keep changed evidence, not a copy of every identical bank poll."""
    seen = attempt.observationState is not None
    attempt.observationVersion += 1
    values: dict[str, object] = {"disputed": attempt.disputed or observation.disputed}
    if not stale:
        values.update(
            observationState=observation.state.value,
            observationReason=observation.uncertainty_reason.value if observation.uncertainty_reason is not None else None,
            providerOrderStatus=observation.provider_order_status,
            providerActionCode=observation.provider_action_code,
            providerPaymentState=observation.provider_payment_state,
        )
    changes = []
    for name, value in values.items():
        previous = getattr(attempt, name)
        if previous != value:
            setattr(attempt, name, value)
            changes.append((name, previous, value))
    # The first ordinary observation remains in the row itself. Its later change
    # records the previous value; a first disputed/unknown fact is significant now.
    if changes and (seen or observation.disputed or observation.state == GatewayState.unknown):
        Log.updated(attempt, None, changes=[*changes, ("source", None, "bank_status")], now=now, commit=False, db_sess=session)


def _matches_payment(order: Order, attempt: PaymentAttempt, observation: PaymentObservation) -> bool:
    return (
        _observation_valid(observation)
        and observation.merchant_order_id == attempt.merchantOrderId
        and attempt.bankOrderId in (None, observation.bank_order_id)
        and observation.amount_kopecks == attempt.expectedAmountKopecks
        and observation.currency == attempt.currency
        and attempt.expectedAmountKopecks == order.total * 100
        and attempt.currency == order.currency
    )


@dataclass(frozen=True)
class _PaymentFacts:
    previous_observation_version: int
    stale: bool
    full: bool
    first_full: bool


def _record_payment(
    order: Order, attempt: PaymentAttempt, observation: PaymentObservation, instant: datetime, session: Session,
) -> _PaymentFacts:
    attempt.bankOrderId = observation.bank_order_id
    old_paid, old_refunded = attempt.paidAmountKopecks, attempt.refundedAmountKopecks
    stale = observation.paid_amount_kopecks < old_paid or observation.refunded_amount_kopecks < old_refunded
    attempt.paidAmountKopecks = max(old_paid, observation.paid_amount_kopecks)
    attempt.refundedAmountKopecks = max(old_refunded, observation.refunded_amount_kopecks)
    attempt.checkedAt = instant
    previous_observation_version = attempt.observationVersion
    _record_observation(attempt, observation, stale, instant, session)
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
    return _PaymentFacts(previous_observation_version, stale, full, first_full)


def _can_confirm(
    order: Order, attempt: PaymentAttempt, observation: PaymentObservation, facts: _PaymentFacts, confirmation: _ReviewConfirmation,
) -> bool:
    return (
        confirmation.attempt_id == attempt.id
        and confirmation.merchant_order_id == attempt.merchantOrderId
        and confirmation.observation_version == facts.previous_observation_version
        and confirmation.attention_code == order.attentionCode
        and order.attentionCode in _RESOLVABLE_ATTENTION
        and not facts.stale
        and observation.state == GatewayState.paid
        and observation.uncertainty_reason is None
        and facts.full
        and not attempt.refundedAmountKopecks
        and not attempt.disputed
        and order.reservationState == (ReservationState.consumed if order.issuedAt is not None else ReservationState.held)
    )



def _confirm_payment(order: Order, attempt: PaymentAttempt, confirmation: _ReviewConfirmation, instant: datetime, session: Session) -> None:
    previous_payment, previous_fulfillment, previous_reason = order.paymentState, order.fulfillmentState, order.attentionCode
    attempt.state, attempt.activeSlot, attempt.errorCode = PaymentState.paid, None, None
    order.paymentState, order.attentionCode = PaymentState.paid, None
    if order.issuedAt is None:
        order.fulfillmentState = FulfillmentState.pending
        BackgroundJob.enqueue(JobKind.issue_order, order.id, now=instant, db_sess=session)
    Log.updated(
        order,
        None,
        changes=[
            ("paymentState", previous_payment, order.paymentState),
            ("fulfillmentState", previous_fulfillment, order.fulfillmentState),
            ("attentionCode", previous_reason, None),
            ("source", None, "operator_bank_verification"),
            ("operator", None, confirmation.operator),
            ("bankEvidenceRef", None, confirmation.reference),
        ],
        now=instant,
        commit=False,
        db_sess=session,
    )



def _apply_payment_state(
    locked: LockedOrder, attempt: PaymentAttempt, observation: PaymentObservation, facts: _PaymentFacts, instant: datetime, session: Session,
) -> None:
    order = locked.order
    if attempt.disputed:
        _attention(order, attempt, "payment_disputed", instant, session)
        return
    if order.reservationState == ReservationState.released and attempt.paidAmountKopecks:
        order.fulfillmentState = FulfillmentState.manual_review
        _attention(order, attempt, "payment_after_release", instant, session)
        return
    if order.attentionCode == "previous_payment_conflict":
        return
    if facts.stale and order.fulfillmentState == FulfillmentState.issued and order.attentionCode in (None, "payment_refunded"):
        # A lower cumulative amount cannot confirm the current outcome of a refund notification.
        attempt.errorCode = "bank_stale_status"
        return
    if attempt.refundedAmountKopecks:
        if order.issuedAt is None:
            order.fulfillmentState = FulfillmentState.manual_review
        if observation.state != GatewayState.paid or not facts.full or observation.uncertainty_reason is not None:
            _attention(order, attempt, "payment_state_unverified", instant, session)
            return
        _attention(order, attempt, "payment_refunded", instant, session)
        if order.fulfillmentState == FulfillmentState.issued:
            # The operator still has to identify the returned tickets. Polling itself succeeded.
            attempt.errorCode = None
        return
    if order.fulfillmentState == FulfillmentState.manual_review:
        # A historical deposit and even a fresh paid response cannot clear a
        # decision that requires an operator. Stale responses are no exception.
        return
    if observation.state == GatewayState.unknown and not facts.stale:
        if attempt.paidAmountKopecks and order.issuedAt is None:
            order.fulfillmentState = FulfillmentState.manual_review
        reason = "payment_" + observation.uncertainty_reason.value if observation.uncertainty_reason is not None else "payment_state_unverified"
        _attention(order, attempt, reason, instant, session)
        return
    if facts.full and (observation.state == GatewayState.paid or facts.stale and attempt.state == PaymentState.paid):
        attempt.state, attempt.activeSlot = PaymentState.paid, None
        order.paymentState = PaymentState.paid
        attempt.errorCode = None
        if order.fulfillmentState == FulfillmentState.pending and order.reservationState == ReservationState.held:
            order.attentionCode = None
            BackgroundJob.enqueue(JobKind.issue_order, order.id, now=instant, preserve_retry=not facts.first_full, db_sess=session)
        return
    if facts.first_full:
        if order.issuedAt is None:
            order.fulfillmentState = FulfillmentState.manual_review
        _attention(order, attempt, "payment_state_unverified", instant, session)
        return
    if order.paidAt is not None:
        # A stale unpaid response cannot erase a confirmed full deposit.
        return
    if observation.state == GatewayState.closed and not attempt.paidAmountKopecks:
        if order.reservationState == ReservationState.held:
            _release(order, attempt, locked.event, "bank_closed", instant, session)
        return
    if attempt.paidAmountKopecks:
        order.fulfillmentState = FulfillmentState.manual_review
        _attention(order, attempt, "payment_partial", instant, session)
        return
    if order.reservationState == ReservationState.released:
        return
    if observation.state == GatewayState.paid:
        _attention(order, attempt, "payment_amount_unverified", instant, session)
        return
    previous_payment, previous_reason = order.paymentState, order.attentionCode
    attempt.state = order.paymentState = PaymentState.pending
    attempt.errorCode = None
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


def _replace_declined(
    order: Order, attempt: PaymentAttempt, gateway: PaymentGateway, instant: datetime, session: Session,
) -> None:
    merchant_id = uuid4().hex
    gateway.validate_registration(_request(order, merchant_id, session))
    attempt.state, attempt.activeSlot = PaymentState.closed, None
    session.flush()  # Free the unique active slot before inserting its successor in this transaction.
    session.add(PaymentAttempt(
        orderId=order.id,
        number=attempt.number + 1,
        merchantOrderId=merchant_id,
        expectedAmountKopecks=attempt.expectedAmountKopecks,
        createdAt=instant.replace(microsecond=0),
        startRequestId=str(uuid4()),
        gatewayFingerprint=attempt.gatewayFingerprint,
    ))
    order.paymentState = PaymentState.registering
    BackgroundJob.enqueue(JobKind.reconcile_payment, order.id, now=instant, db_sess=session)
    Log.updated(attempt, None, changes=[("state", PaymentState.pending, PaymentState.closed), ("source", None, "payment_retry")],
                now=instant, commit=False, db_sess=session)


def _apply_observation(
    order_id: int,
    observation: PaymentObservation,
    gateway: PaymentGateway,
    now: datetime | None,
    *,
    merchant_id: str,
    lookup_started: datetime | None = None,
    lookup_version: int | None = None,
    replace_number: int = 0,
    confirmation: _ReviewConfirmation | None = None,
) -> _FormCheck | None:
    profile = _profile(gateway)

    def apply(session: Session) -> _FormCheck | None:
        locked = _require_order(session, order_id=order_id)
        order = locked.order
        attempts = lock_payment_attempts(order, session)
        attempt = next((item for item in attempts if item.merchantOrderId == merchant_id), None)
        if attempt is None:
            return
        latest = attempts[-1]
        instant = _now(now)
        matched = _matches_payment(order, attempt, observation)
        if lookup_version is not None and attempt.observationVersion != lookup_version and matched and not (
            observation.paid_amount_kopecks or observation.refunded_amount_kopecks or observation.disputed
        ):
            # A duplicate callback may advance the job again. Keep the latest poll cooldown,
            # but never clear the outstanding check marker on an older registration.
            if attempt is latest and (attempt.checkedAt is None or attempt.checkedAt < instant):
                attempt.checkedAt = instant
            return  # A newer callback or status supersedes this unpaid observation.
        if attempt is not latest:
            attempt.observationVersion += 1
            if attempt.gatewayFingerprint != profile or not matched:
                attempt.errorCode = "previous_payment_unverified"
                attempt.checkedAt = None
                return
            if not (observation.paid_amount_kopecks or observation.refunded_amount_kopecks or observation.disputed):
                if observation.state in (GatewayState.closed, GatewayState.declined):
                    attempt.checkedAt, attempt.errorCode = instant, None
                else:
                    attempt.checkedAt, attempt.errorCode = None, "previous_payment_unverified"
                return
            _record_payment(order, attempt, observation, instant, session)
            order.fulfillmentState = FulfillmentState.manual_review
            _attention(order, latest, "previous_payment_conflict", instant, session)
            return
        if attempt.gatewayFingerprint != profile:
            _attention(order, attempt, "payment_profile_changed", instant, session)
            return
        if not matched:
            _attention(order, attempt, "payment_observation_mismatch", instant, session)
            return
        facts = _record_payment(order, attempt, observation, instant, session)
        logging.info(
            "sales_bank_status order_id=%s attempt=%s status=%s orderStatus=%s actionCode=%s paymentState=%s "
            "paid_kopecks=%s refunded_kopecks=%s disputed=%s stale=%s reason=%s",
            order_id, attempt.number, observation.state.value, observation.provider_order_status, observation.provider_action_code,
            observation.provider_payment_state, observation.paid_amount_kopecks, observation.refunded_amount_kopecks, observation.disputed,
            facts.stale, observation.uncertainty_reason.value if observation.uncertainty_reason else "-",
        )
        if current_payment(attempts) is None:
            # Preserve the latest financial verdict even while an earlier callback
            # blocks fulfillment. Neither release nor replacement is allowed yet.
            if attempt.paidAmountKopecks or attempt.disputed:
                _apply_payment_state(locked, attempt, observation, facts, instant, session)
            return
        # A verified refusal ends the bank registration. The buyer keeps the reservation until its deadline.
        if (
            observation.state == GatewayState.declined and not facts.stale and observation.uncertainty_reason is None
            and not attempt.paidAmountKopecks and not attempt.refundedAmountKopecks and not attempt.disputed
        ):
            if lookup_started is not None and lookup_started >= order.expiresAt and order.reservationState == ReservationState.held and (
                order.paidAt is None and order.fulfillmentState != FulfillmentState.manual_review
            ):
                _release(order, attempt, locked.event, "bank_closed", instant, session)
                return
            if replace_number == attempt.number and _can_retry(order, attempt, instant):
                _replace_declined(order, attempt, gateway, instant, session)
                return
        if confirmation is not None and _can_confirm(order, attempt, observation, facts, confirmation):
            _confirm_payment(order, attempt, confirmation, instant, session)
            return
        _apply_payment_state(locked, attempt, observation, facts, instant, session)
        return _FormCheck(attempt.merchantOrderId, attempt.observationVersion)

    for acknowledgement in range(2):
        try:
            return retry_sales_transaction(apply)
        except IntegrityError as error:
            if not _bank_identity_conflict(error):
                raise
            _gateway_error(order_id, "payment_bank_identity_conflict", now, merchant_id=merchant_id)
            return
        except DBAPIError as error:
            if not _recoverable_acknowledgement(error) or acknowledgement:
                raise
            # Reapply only normalized DB facts, never another bank request.
    raise RuntimeError("Unreachable payment acknowledgement recovery")


def _reconciliation_result(order_id: int) -> ReconcileResult:
    with db_session.create_session() as session:
        order = Order.get(order_id, db_sess=session)
        if order is None:
            return ReconcileResult(ReconcileStatus.not_found)
        attempts = PaymentAttempt.query(db_sess=session).filter_by(orderId=order_id).order_by(PaymentAttempt.number).all()
        attempt = current_payment(attempts)
        outstanding = next((item for item in attempts[:-1] if item.checkedAt is None), None)
        if outstanding is not None and order.attentionCode != "previous_payment_conflict":
            return ReconcileResult(
                ReconcileStatus.pending, order.paymentState.value, order.reservationState.value, order.fulfillmentState.value, outstanding.errorCode,
            )
        if (
            order.paymentState == PaymentState.paid and order.fulfillmentState == FulfillmentState.issued
            and order.attentionCode in (None, "payment_refunded") and attempt is not None and not attempt.disputed
        ):
            # A past deposit says nothing about a new refund notification when the status lookup failed.
            if attempt.errorCode:
                return ReconcileResult(
                    ReconcileStatus.pending, order.paymentState.value, order.reservationState.value, order.fulfillmentState.value, attempt.errorCode,
                )
            if order.attentionCode == "payment_refunded" and attempt.refundedAmountKopecks:
                return ReconcileResult(
                    ReconcileStatus.refunded, order.paymentState.value, order.reservationState.value, order.fulfillmentState.value,
                )
        if (
            order.fulfillmentState == FulfillmentState.manual_review
            or order.paymentState == PaymentState.manual_review
            or order.issuedAt is not None
            and order.attentionCode is not None
        ):
            status = ReconcileStatus.manual_review
        elif order.paymentState == PaymentState.closed:
            status = ReconcileStatus.closed
        elif order.paymentState == PaymentState.paid:
            status = ReconcileStatus.paid
        elif not attempts:
            status = ReconcileStatus.not_started
        elif attempt is None:
            status = ReconcileStatus.manual_review
        else:
            status = ReconcileStatus.pending
        return ReconcileResult(
            status,
            order.paymentState.value,
            order.reservationState.value,
            order.fulfillmentState.value,
            order.attentionCode or (attempt.errorCode if attempt is not None else None),
        )
