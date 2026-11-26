"""Bounded cron consumer; external effects never run inside a queue transaction."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic, perf_counter

from bafser import Log, PublicError, db_session, get_datetime_utc
from flask import current_app
from sqlalchemy import and_, exists, or_, select

from data.background_job import BackgroundJob, JobKind, JobLease, JobState
from data.order import Order
from data.order_delivery import DeliveryConfig, deliver_order, exhaust_order_delivery, retry_order_delivery
from data.order_fulfillment import IssueStatus, issue_order
from data.payment_attempt import PaymentAttempt
from data.payment_commands import ReconcileStatus, reconcile_order_payment
from data.public_catalog import publish_catalog
from data.rate_limit_bucket import RateLimitBucket
from data.sales_commands import expire_order, retry_sales_transaction
from data.sales_config import SalesConfig, get_sales_config
from data.sales_states import DeliveryState, FulfillmentState, PaymentState, ReservationState
from utils.dates import as_utc_naive
from utils.file_lock import try_file_lock
from utils.sales_gateway import get_sales_gateway
from utils.ticket_spool import SpoolError, cleanup_spooled_png

_SAFE_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
_PRIORITY = (JobKind.expire_order, JobKind.issue_order, JobKind.reconcile_payment, JobKind.publish_catalog, JobKind.deliver_order)


@dataclass(frozen=True)
class WorkerConfig:
    budget_seconds: float = 40
    max_jobs: int = 20
    lease_seconds: int = 120
    poll_seconds: int = 30
    max_attempts: int = 8
    retry_base_seconds: int = 60
    retry_max_seconds: int = 3600
    recovery_limit: int = 20
    cleanup_limit: int = 10000

    def __post_init__(self) -> None:
        if (
            type(self.budget_seconds) not in (float, int)
            or not math.isfinite(self.budget_seconds)
            or not 0 < self.budget_seconds <= 3600
            or self.lease_seconds <= self.budget_seconds
            or any(
                type(value) is not int or value < 1
                for value in (
                    self.max_jobs,
                    self.lease_seconds,
                    self.poll_seconds,
                    self.max_attempts,
                    self.retry_base_seconds,
                    self.retry_max_seconds,
                    self.recovery_limit,
                    self.cleanup_limit,
                )
            )
            or not self.retry_base_seconds <= self.retry_max_seconds <= 86400
            or self.cleanup_limit > 10000
        ):
            raise ValueError("Invalid sales worker limits")


@dataclass(frozen=True)
class WorkerReport:
    processed: int = 0
    completed: int = 0
    deferred: int = 0
    failed: int = 0
    lost_leases: int = 0
    recovered: int = 0
    cleaned: int = 0
    rate_buckets_cleaned: int = 0
    busy: bool = False


@dataclass(frozen=True)
class _JobResult:
    done: bool
    retry_after: int | None = None
    error_code: str | None = None
    deferred_retry: bool = False


@dataclass(frozen=True)
class _OrderState:
    expires_at: datetime
    reservation: ReservationState
    payment: PaymentState
    fulfillment: FulfillmentState
    delivery: DeliveryState
    paid: bool
    issued: bool
    attention: str | None
    checked_at: datetime | None
    payment_error: str | None


def _now() -> datetime:
    return as_utc_naive(get_datetime_utc())


def _code(value: object, fallback: str = "sales_job_failed") -> str:
    return value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else fallback


def _state(order_id: int) -> _OrderState | None:
    with db_session.create_session() as session:
        order = Order.get(order_id, db_sess=session)
        if order is None:
            return None
        # Current reads avoid an old checkedAt after a slow DB read. The short
        # scheduler session is closed before any command acquires Event locks.
        attempts = (
            session.execute(
                select(PaymentAttempt)
                .where(PaymentAttempt.orderId == order_id)
                .order_by(PaymentAttempt.id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True),
            )
            .scalars()
            .all()
        )
        attempt = attempts[0] if len(attempts) == 1 else None
        return _OrderState(
            order.expiresAt,
            order.reservationState,
            order.paymentState,
            order.fulfillmentState,
            order.deliveryState,
            order.paidAt is not None,
            order.issuedAt is not None,
            order.attentionCode,
            attempt.checkedAt if attempt is not None else None,
            attempt.errorCode if attempt is not None else None,
        )


def _missing_jobs(limit: int) -> int:
    """Repair only missing/incorrectly completed signals; never reset failures."""
    payment = exists(select(PaymentAttempt.id).where(PaymentAttempt.orderId == Order.id))
    waiting_payment = exists(
        select(PaymentAttempt.id).where(
            PaymentAttempt.orderId == Order.id,
            PaymentAttempt.state.in_((PaymentState.registering, PaymentState.pending, PaymentState.unknown, PaymentState.manual_review)),
        )
    )
    conditions = (
        (JobKind.expire_order, (Order.reservationState == ReservationState.held) & ~payment & Order.paidAt.is_(None)),
        (
            JobKind.issue_order,
            (Order.reservationState == ReservationState.held) & Order.paidAt.is_not(None) & (Order.fulfillmentState == FulfillmentState.pending),
        ),
        (JobKind.reconcile_payment, waiting_payment & (Order.fulfillmentState == FulfillmentState.pending)),
        (JobKind.deliver_order, Order.issuedAt.is_not(None) & Order.deliveryState.in_((DeliveryState.pending, DeliveryState.partial))),
    )
    recovered = 0
    for kind, condition in conditions:
        active_signal = exists(
            select(BackgroundJob.id).where(
                BackgroundJob.kind == kind,
                BackgroundJob.referenceId == Order.id,
                or_(BackgroundJob.state != JobState.done, BackgroundJob.lastErrorCode.is_not(None)),
            )
        )

        def enqueue(session, *, job_kind=kind, needs_work=condition, already_queued=active_signal):
            rows = session.execute(select(Order.id, Order.expiresAt).where(needs_work, ~already_queued).order_by(Order.id).limit(limit)).all()
            instant = _now()
            for identifier, expires_at in rows:
                BackgroundJob.enqueue(
                    job_kind,
                    identifier,
                    now=instant,
                    run_after=expires_at if job_kind == JobKind.expire_order else instant,
                    preserve_retry=True,
                    db_sess=session,
                )
            return len(rows)

        recovered += retry_sales_transaction(enqueue)
    return recovered


def _claim(config: WorkerConfig) -> JobLease | None:
    # Healthy polls become due again before the next cron. Give the remaining
    # kinds one age-ordered queue so those polls cannot displace mail/catalog forever.
    groups = ((_PRIORITY[0],), (_PRIORITY[1],), _PRIORITY[2:])
    for kinds in groups:
        lease = retry_sales_transaction(
            lambda session, job_kinds=kinds: BackgroundJob.claim(
                kinds=job_kinds,
                lease_seconds=config.lease_seconds,
                db_sess=session,
            )
        )
        if lease is not None:
            return lease
    return None


def _execute(lease: JobLease, config: WorkerConfig, sales: SalesConfig) -> _JobResult:
    if lease.kind == JobKind.publish_catalog:
        published = publish_catalog(lease.reference_id, config=sales)
        return _JobResult(done=published, retry_after=None if published else 5)
    if lease.kind == JobKind.deliver_order:
        delivery = current_app.config.get("SALES_DELIVERY_CONFIG")
        transport = current_app.extensions.get("sales_mail_transport")
        if not isinstance(delivery, DeliveryConfig) or transport is None or transport.testing_only and not current_app.testing:
            return _JobResult(done=False, error_code="delivery_unavailable")
        result = deliver_order(lease.reference_id, lease=lease, config=delivery, transport=transport)
        return _JobResult(result.done, result.retry_after, result.error_code)

    state = _state(lease.reference_id)
    if state is None:
        return _JobResult(done=True)
    if lease.kind == JobKind.expire_order:
        remaining = math.ceil((state.expires_at - _now()).total_seconds())
        if remaining > 0 and state.reservation == ReservationState.held and not state.paid:
            return _JobResult(done=False, retry_after=remaining)
        expire_order(lease.reference_id)
        return _JobResult(done=True)
    if lease.kind == JobKind.issue_order:
        issued = issue_order(lease.reference_id)
        if issued.status in (IssueStatus.issued, IssueStatus.already_issued, IssueStatus.not_found, IssueStatus.not_ready):
            return _JobResult(done=True)
        return _JobResult(done=True, error_code=_code(issued.reason, "fulfillment_manual_review"))
    if lease.kind != JobKind.reconcile_payment:
        return _JobResult(done=True, error_code="unsupported_sales_job")

    instant = _now()
    if state.checked_at is not None:
        delay = math.ceil((state.checked_at + timedelta(seconds=config.poll_seconds) - instant).total_seconds())
        if delay > 0:
            if state.payment_error:
                return _JobResult(done=False, retry_after=delay, error_code=_code(state.payment_error), deferred_retry=True)
            return _JobResult(done=False, retry_after=delay)
    reconciled = reconcile_order_payment(lease.reference_id, gateway=get_sales_gateway())
    if reconciled.status == ReconcileStatus.manual_review:
        return _JobResult(done=True, error_code=_code(reconciled.reason, "payment_manual_review"))
    if reconciled.reconciliation_done:
        return _JobResult(done=True)
    if reconciled.reason:
        return _JobResult(done=False, error_code=_code(reconciled.reason))
    return _JobResult(done=False, retry_after=config.poll_seconds)


def _finish(lease: JobLease, outcome: _JobResult, config: WorkerConfig, *, duration_ms: int | None = None) -> str:
    if outcome.deferred_retry:
        saved = retry_sales_transaction(
            lambda session: BackgroundJob.postpone_retry(
                lease,
                retry_after=outcome.retry_after or config.poll_seconds,
                error_code=_code(outcome.error_code),
                duration_ms=duration_ms,
                db_sess=session,
            )
        )
        return "deferred" if saved else "lost_leases"
    if outcome.error_code is None:
        if outcome.done:
            saved = retry_sales_transaction(lambda session: BackgroundJob.complete(lease, duration_ms=duration_ms, db_sess=session))
            return "completed" if saved else "lost_leases"
        saved = retry_sales_transaction(
            lambda session: BackgroundJob.defer(
                lease,
                retry_after=outcome.retry_after or config.poll_seconds,
                duration_ms=duration_ms,
                db_sess=session,
            )
        )
        return "deferred" if saved else "lost_leases"

    code = _code(outcome.error_code)
    with db_session.create_session() as session:
        job = BackgroundJob.get(lease.job_id, db_sess=session)
        attempts = job.attempts if job is not None else 0
    if outcome.done or attempts >= config.max_attempts:
        if lease.kind == JobKind.deliver_order:
            exhaust_order_delivery(lease.reference_id, error_code=code, lease=lease)
        saved = retry_sales_transaction(lambda session: BackgroundJob.fail(lease, error_code=code, duration_ms=duration_ms, db_sess=session))
        return "failed" if saved else "lost_leases"
    delay = min(config.retry_max_seconds, config.retry_base_seconds * 2 ** min(max(attempts - 1, 0), 30))
    delay = max(delay, outcome.retry_after or 1)
    if lease.kind == JobKind.reconcile_payment:
        delay = max(delay, config.poll_seconds)
    saved = retry_sales_transaction(
        lambda session: BackgroundJob.retry(
            lease,
            retry_after=delay,
            error_code=code,
            preserve_delay=True,
            duration_ms=duration_ms,
            db_sess=session,
        )
    )
    return "deferred" if saved else "lost_leases"


def run_worker(*, config: WorkerConfig | None = None, sales_config: SalesConfig | None = None) -> WorkerReport:
    """Run one cooperative budget; an admitted external call is not forcibly killed."""
    config = config if config is not None else current_app.config.get("SALES_WORKER_CONFIG", WorkerConfig())
    if not isinstance(config, WorkerConfig):
        raise ValueError("Invalid sales worker configuration")
    sales = sales_config if sales_config is not None else get_sales_config()
    if sales.private_dir is None:
        raise ValueError("A persistent private sales directory is required")
    with try_file_lock(sales.private_dir / "worker.lock") as acquired:
        if not acquired:
            return WorkerReport(busy=True)
        deadline = monotonic() + config.budget_seconds
        recovered = 0
        try:
            recovered = _missing_jobs(config.recovery_limit)
        except Exception:
            logging.exception("sales_signal_recovery_failed")
        cleaned = 0
        rate_cleaned = 0
        if monotonic() < deadline:
            from utils.catalog_recovery import recover_catalogs

            if sales.catalog_dir is not None:
                try:
                    recovered += recover_catalogs(config=sales, limit=config.recovery_limit)
                except Exception:
                    logging.exception("sales_catalog_recovery_failed")
        delivery = current_app.config.get("SALES_DELIVERY_CONFIG")
        if monotonic() < deadline:
            try:
                rate_cleaned = retry_sales_transaction(
                    lambda session: RateLimitBucket.purge_expired(
                        now=_now(),
                        limit=config.cleanup_limit,
                        db_sess=session,
                    )
                )
            except Exception:
                logging.exception("sales_rate_cleanup_failed")
        if isinstance(delivery, DeliveryConfig) and monotonic() < deadline:
            try:
                cleaned = cleanup_spooled_png(now=_now(), config=delivery.spool, limit=config.cleanup_limit)
            except (OSError, SpoolError):
                logging.exception("sales_spool_cleanup_failed")
        counts = dict(completed=0, deferred=0, failed=0, lost_leases=0)
        processed = 0
        while processed < config.max_jobs and monotonic() < deadline:
            lease = _claim(config)
            if lease is None:
                break
            started = perf_counter()
            try:
                outcome = _execute(lease, config, sales)
            except PublicError as error:
                outcome = _JobResult(done=False, error_code=_code(error.code))
            except Exception:
                logging.exception("sales_job_failed kind=%s reference_id=%s", lease.kind.value, lease.reference_id)
                outcome = _JobResult(done=False, error_code="sales_job_failed")
            duration_ms = max(0, round((perf_counter() - started) * 1000))
            result = _finish(lease, outcome, config, duration_ms=duration_ms)
            counts[result] += 1
            processed += 1
            if outcome.error_code:
                logging.warning(
                    "sales_job_attention kind=%s reference_id=%s code=%s", lease.kind.value, lease.reference_id, _code(outcome.error_code)
                )
        return WorkerReport(
            processed=processed,
            recovered=recovered,
            cleaned=cleaned,
            rate_buckets_cleaned=rate_cleaned,
            completed=counts["completed"],
            deferred=counts["deferred"],
            failed=counts["failed"],
            lost_leases=counts["lost_leases"],
        )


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
    from data.order_item import OrderItem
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
    from data.delivery_part import DeliveryPart
    from data.order_item import OrderItem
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
            "guidance": _order_guidance(order),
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


def _order_guidance(order: Order) -> str:
    if order.fulfillmentState == FulfillmentState.manual_review or order.attentionCode is not None:
        return "Сверьте исходную транзакцию и историю заказа. Не снимайте ручную проверку и не отмечайте оплату прямым изменением БД."
    if order.paidAt is not None and order.issuedAt is None:
        return "Оплата подтверждена. Проверьте задание issue_order; повтор задания не должен создавать второй комплект билетов."
    if order.issuedAt is not None and order.deliveryState != DeliveryState.sent:
        return "Билеты выпущены. Проверьте deliver_order и части писем; повтор неизвестной отправки может дать дубликат письма."
    if order.reservationState == ReservationState.held and order.expiresAt <= _now():
        return (
            "Сверьте статус в банке. Таймер, отказ или один ответ «не найден» не разрешают снять бронь; нужно подтверждение окончательного закрытия."
        )
    return "Проверьте финансовые факты, текущие билеты и партии писем. История изменений доступна через order --history."
