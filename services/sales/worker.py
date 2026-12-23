"""Bounded cron consumer; external effects never run inside a queue transaction."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic, perf_counter

from bafser import PublicError, db_session, get_datetime_utc
from flask import current_app
from sqlalchemy import exists, or_, select

from data.rate_limit import RateLimitBucket
from data.sales.jobs import BackgroundJob, JobKind, JobLease, JobState
from data.sales.order import Order
from data.sales.payment import PaymentAttempt
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
from services.sales.catalog import publish_catalog
from services.sales.config import SalesConfig, get_sales_config
from services.sales.delivery import DeliveryConfig, deliver_order, exhaust_order_delivery
from services.sales.orders import IssueStatus, expire_order, issue_order, retry_sales_transaction, unchecked_closed_payment
from services.sales.payments import ReconcileStatus, get_sales_gateway, reconcile_order_payment
from services.sales.spool import SpoolError, cleanup_spooled_png
from services.sales.ticket_files import cleanup_ticket_files
from utils.dates import as_utc_naive
from utils.diagnostics import describe_failure
from utils.file_lock import try_file_lock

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
class JobReport:
    job_id: int
    kind: str
    reference_id: int
    result: str
    duration_ms: int
    code: str | None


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
    public_png_cleaned: int = 0
    ticket_indexes_cleaned: int = 0
    jobs: tuple[JobReport, ...] = ()
    busy: bool = False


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
        except Exception as error:
            logging.error("sales_signal_recovery_failed %s", describe_failure(error))
        cleaned = 0
        rate_cleaned = 0
        public_cleaned = indexes_cleaned = 0
        if monotonic() < deadline:
            from services.sales.catalog import recover_catalogs

            if sales.catalog_dir is not None:
                try:
                    recovered += recover_catalogs(config=sales, limit=config.recovery_limit)
                except Exception as error:
                    logging.error("sales_catalog_recovery_failed %s", describe_failure(error))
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
            except Exception as error:
                logging.error("sales_rate_cleanup_failed %s", describe_failure(error))
        if isinstance(delivery, DeliveryConfig) and monotonic() < deadline:
            try:
                cleaned = cleanup_spooled_png(now=_now(), config=delivery.spool, limit=config.cleanup_limit)
            except (OSError, SpoolError) as error:
                logging.error("sales_spool_cleanup_failed %s", describe_failure(error))
        if monotonic() < deadline:
            try:
                public_cleaned, indexes_cleaned = cleanup_ticket_files(sales, now=_now(), limit=config.cleanup_limit)
            except OSError as error:
                logging.error("ticket_file_cleanup_failed %s", describe_failure(error))
        counts = dict(completed=0, deferred=0, failed=0, lost_leases=0)
        jobs: list[JobReport] = []
        while len(jobs) < config.max_jobs and monotonic() < deadline:
            lease = _claim(config)
            if lease is None:
                break
            started = perf_counter()
            try:
                outcome = _execute(lease, config, sales)
            except PublicError as error:
                outcome = _JobResult(done=False, error_code=_code(error.code))
            except Exception as error:
                logging.error("sales_job_failed job_id=%s kind=%s reference_id=%s %s",
                              lease.job_id, lease.kind.value, lease.reference_id, describe_failure(error))
                outcome = _JobResult(done=False, error_code="sales_job_failed")
            duration_ms = max(0, round((perf_counter() - started) * 1000))
            result = _finish(lease, outcome, config, duration_ms=duration_ms)
            counts[result] += 1
            code = _code(outcome.error_code) if outcome.error_code else None
            jobs.append(JobReport(lease.job_id, lease.kind.value, lease.reference_id, result, duration_ms, code))
            if code or result == "lost_leases":
                logging.warning(
                    "sales_job_attention kind=%s reference_id=%s code=%s job_id=%s result=%s duration_ms=%s",
                    lease.kind.value, lease.reference_id, code or "lease_lost", lease.job_id, result, duration_ms,
                )
        return WorkerReport(
            processed=len(jobs),
            jobs=tuple(jobs),
            recovered=recovered,
            cleaned=cleaned,
            rate_buckets_cleaned=rate_cleaned,
            public_png_cleaned=public_cleaned,
            ticket_indexes_cleaned=indexes_cleaned,
            completed=counts["completed"],
            deferred=counts["deferred"],
            failed=counts["failed"],
            lost_leases=counts["lost_leases"],
        )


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
    paid: bool
    checked_at: datetime | None
    payment_error: str | None


def _now() -> datetime:
    return as_utc_naive(get_datetime_utc())


def _code(value: object, fallback: str = "sales_job_failed") -> str:
    return value if isinstance(value, str) and _SAFE_CODE.fullmatch(value) else fallback


def _state(order_id: int, *, check_payment: bool) -> _OrderState | None:
    with db_session.create_session() as session:
        order = session.execute(
            select(Order.expiresAt, Order.reservationState, Order.paidAt).where(Order.id == order_id)
        ).one_or_none()
        if order is None:
            return None
        attempt = None
        if check_payment:
            # Read the latest check time even after waiting on another worker.
            attempt = session.execute(
                select(PaymentAttempt.checkedAt, PaymentAttempt.errorCode)
                .where(PaymentAttempt.orderId == order_id)
                .order_by(PaymentAttempt.number.desc()).limit(1)
                .with_for_update(read=True)
            ).first()
        return _OrderState(
            order.expiresAt,
            order.reservationState,
            order.paidAt is not None,
            attempt.checkedAt if attempt is not None else None,
            attempt.errorCode if attempt is not None else None,
        )


def _missing_jobs(limit: int) -> int:
    """Repair only missing/incorrectly completed signals; never reset failures."""
    payment = exists(select(PaymentAttempt.id).where(PaymentAttempt.orderId == Order.id))
    unchecked = unchecked_closed_payment()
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
            (Order.reservationState == ReservationState.held) & Order.paidAt.is_not(None) & (Order.paymentState == PaymentState.paid)
            & (Order.fulfillmentState == FulfillmentState.pending) & ~unchecked,
        ),
        (JobKind.reconcile_payment, unchecked | (waiting_payment & (Order.fulfillmentState == FulfillmentState.pending))),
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

    if lease.kind == JobKind.issue_order:
        issued = issue_order(lease.reference_id)
        if issued.status in (IssueStatus.issued, IssueStatus.already_issued, IssueStatus.not_found, IssueStatus.not_ready):
            return _JobResult(done=True)
        return _JobResult(done=True, error_code=_code(issued.reason, "fulfillment_manual_review"))

    state = _state(lease.reference_id, check_payment=lease.kind == JobKind.reconcile_payment)
    if state is None:
        return _JobResult(done=True)
    if lease.kind == JobKind.expire_order:
        remaining = math.ceil((state.expires_at - _now()).total_seconds())
        if remaining > 0 and state.reservation == ReservationState.held and not state.paid:
            return _JobResult(done=False, retry_after=remaining)
        expire_order(lease.reference_id)
        return _JobResult(done=True)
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
    # Keep unresolved payments under reconciliation after expiry, with fewer calls to the bank.
    retry_after = config.poll_seconds
    if instant >= state.expires_at:
        retry_after = max(retry_after, 3600 if instant >= state.expires_at + timedelta(minutes=30) else 300)
    return _JobResult(done=False, retry_after=retry_after)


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
                # A new signal interrupts the long post-expiry pause but keeps the normal polling interval.
                max_signal_delay=config.poll_seconds if lease.kind == JobKind.reconcile_payment else None,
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
