from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from email.parser import BytesParser
from email.policy import SMTP
import json
import sys
from types import ModuleType
from typing import TYPE_CHECKING

from bafser import db_session as session_factory
import pytest
from sqlalchemy import delete, event as sql_event
from test_order_delivery import FakeMail
from test_order_delivery import renderer as renderer
from test_order_payments import PaymentCase, _attempt, _start
from test_order_payments import payment_case as payment_case
from test_payment_notifications import _financial_state
from test_sales_commands import NOW
from test_sales_commands import sales_context as sales_context

from data.sales.jobs import BackgroundJob, JobKind, JobState
from data.sales.delivery import DeliveryPart, DeliveryPartState
from data.sales.order import Order
from services.sales.delivery import DeliveryConfig
from data.rate_limit import RateLimitBucket
from services.sales.config import SalesConfig
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
import services.sales.worker as worker
from services.sales import admin
from services.sales.worker import WorkerConfig, run_worker
from data.ticket import Ticket
from utils.file_lock import try_file_lock
from integrations.mail import MailConfig
from utils.ticket_rendering import RenderLimits
from services.sales.spool import SpoolConfig, store_spooled_png

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session


@dataclass
class WorkerCase:
    payment: PaymentCase
    sales: SalesConfig
    instant: datetime = NOW
    elapsed: float = 0

    def run(self, **limits):
        return run_worker(config=WorkerConfig(**limits), sales_config=self.sales)


@pytest.fixture
def worker_case(payment_case: PaymentCase, monkeypatch) -> WorkerCase:
    import data.sales.jobs as jobs
    import services.sales.delivery as delivery
    import services.sales.orders as fulfillment
    import services.sales.payments as payments
    import services.sales.catalog as catalogs
    import services.sales.orders as sales
    import services.sales.catalog as recovery

    case = WorkerCase(payment_case, payment_case.context.config)
    for module in (admin, worker, jobs, delivery, fulfillment, payments, catalogs, sales, recovery):
        monkeypatch.setattr(module, "get_datetime_utc", lambda: case.instant)
    monkeypatch.setattr(worker, "monotonic", lambda: case.elapsed)
    # Publish the initial reservation catalog before scenarios that isolate a
    # single financial retry. Mixed-kind age fairness has its own regression.
    assert case.run(max_jobs=1).completed == 1
    return case


def _job(session: Session, case: WorkerCase, kind: JobKind = JobKind.reconcile_payment) -> BackgroundJob:
    session.rollback()
    return BackgroundJob.query(db_sess=session).filter_by(kind=kind, referenceId=case.payment.order_id).one()


def _job_fact(job: BackgroundJob) -> tuple:
    return job.id, job.state, job.generation, job.attempts, job.runAfter, job.lastErrorCode, job.updatedAt


def _delivery_config(app: Flask, case: WorkerCase, monkeypatch) -> tuple[DeliveryConfig, FakeMail]:
    limits = RenderLimits(max_png_bytes=64 * 1024)
    config = DeliveryConfig(
        SpoolConfig(case.sales.private_dir, max_png_bytes=limits.max_png_bytes),
        MailConfig("tickets@example.test", "support@example.test", 20 * 1024 * 1024), limits,
    )
    mail = FakeMail()
    monkeypatch.setitem(app.config, "SALES_DELIVERY_CONFIG", config)
    monkeypatch.setitem(app.extensions, "sales_mail_transport", mail)
    return config, mail


def test_worker_confirms_issues_and_delivers_without_holding_database_sessions_during_io(
    app: Flask, db_session: Session, worker_case: WorkerCase, renderer, monkeypatch,
):
    case = worker_case
    _start(case.payment)
    merchant_id = _attempt(db_session, case.payment).merchantOrderId
    db_session.rollback()
    case.payment.gateway.pay(merchant_id)
    _, mail = _delivery_config(app, case, monkeypatch)
    original_factory = session_factory.create_session
    sessions = []
    observations = []

    def tracked_session():
        session = original_factory()
        sessions.append(session)
        return session

    monkeypatch.setattr(session_factory, "create_session", tracked_session)

    def inspect_external_io(kind: JobKind):
        assert sessions and all(not session.in_transaction() for session in sessions)
        with original_factory() as reader:
            job = BackgroundJob.query(db_sess=reader).filter_by(kind=kind, referenceId=case.payment.order_id).one()
            assert job.state == JobState.leased and job.leaseToken is not None and job.leaseUntil > case.instant
            if kind == JobKind.deliver_order:
                part = DeliveryPart.query(db_sess=reader).filter_by(orderId=case.payment.order_id).one()
                assert part.state == DeliveryPartState.sending and part.leaseToken == job.leaseToken
            observations.append(kind)

    case.payment.gateway.before_status = lambda lookup: inspect_external_io(JobKind.reconcile_payment)
    mail.before_send = lambda: inspect_external_io(JobKind.deliver_order)
    case.instant = NOW + timedelta(seconds=30)
    first = case.run()
    assert first.failed == first.lost_leases == 0 and first.completed >= 2
    db_session.rollback()
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert order.paymentState == PaymentState.paid and order.fulfillmentState == FulfillmentState.issued
    identifiers = [ticket.id for ticket in Ticket.query(db_sess=db_session).order_by(Ticket.id).all()]
    assert len(identifiers) == 3 and order.reservationState == ReservationState.consumed
    issued_at = order.issuedAt
    db_session.rollback()

    for offset in (31, 32, 33):
        case.instant = NOW + timedelta(seconds=offset)
        report = case.run()
        assert report.failed == report.lost_leases == 0
    db_session.rollback()
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert order.deliveryState == DeliveryState.sent and order.issuedAt == issued_at
    part = DeliveryPart.query(db_sess=db_session).filter_by(orderId=order.id).one()
    assert part.state == DeliveryPartState.sent and part.sentTicketIds == identifiers
    assert len(mail.messages) == 1 and len(case.payment.gateway.register_calls) == len(case.payment.gateway.status_calls) == 1
    message = BytesParser(policy=SMTP).parsebytes(mail.messages[0])
    assert str(message["Message-ID"]) == part.messageId
    assert [attachment.get_filename() for attachment in message.iter_attachments()] == ["Билет 1.png", "Билет 2.png", "Билет 3.png"]
    assert observations == [JobKind.reconcile_payment, JobKind.deliver_order]
    assert len(renderer.calls) == 3
    assert [ticket.id for ticket in Ticket.query(db_sess=db_session).order_by(Ticket.id).all()] == identifiers
    db_session.rollback()
    assert case.run().processed == 0 and len(mail.messages) == 1


def test_refund_notifications_after_issue_remain_repeatable_without_automatic_deletion(
    app: Flask, client, db_session: Session, worker_case: WorkerCase, renderer, monkeypatch, caplog,
):
    caplog.set_level("INFO")
    case = worker_case
    _start(case.payment)
    attempt = _attempt(db_session, case.payment)
    merchant, bank_id = attempt.merchantOrderId, attempt.bankOrderId
    db_session.rollback()
    _, mail = _delivery_config(app, case, monkeypatch)
    case.payment.gateway.pay(merchant)
    for offset in range(30, 34):
        case.instant = NOW + timedelta(seconds=offset)
        assert case.run().failed == 0

    case.instant = NOW + timedelta(minutes=2)
    case.payment.gateway.status_error = "bank_unavailable"
    assert client.get("/api/public/sales/v1/payment-notifications", query_string={"mdOrder": bank_id}).status_code == 200
    outage = case.run()
    assert outage.deferred == 1 and _job(db_session, case).lastErrorCode == "bank_unavailable"
    db_session.rollback()
    case.payment.gateway.status_error = None

    for offset, amount in enumerate((100, 100, 0, case.payment.total_kopecks), start=3):
        case.instant = NOW + timedelta(minutes=offset)
        case.payment.gateway.pay(merchant, refunded_kopecks=amount)
        if offset in (4, 5):  # No new callback after the outage or the stale reply.
            assert client.get("/api/public/sales/v1/payment-notifications", query_string={"mdOrder": bank_id}).status_code == 200
        report = case.run()
        if offset == 5:
            assert report.deferred == 1 and _job(db_session, case).lastErrorCode == "bank_stale_status"
            assert _attempt(db_session, case.payment).refundedAmountKopecks == 100
            db_session.rollback()
            continue
        assert report.completed >= 1 and not report.failed
        job = _job(db_session, case)
        assert job.state == JobState.done and job.lastErrorCode is None
        observed = _attempt(db_session, case.payment)
        assert observed.refundedAmountKopecks == amount and not observed.errorCode
        order = Order.get(case.payment.order_id, db_sess=db_session)
        assert order.attentionCode == "payment_refunded" and order.fulfillmentState == FulfillmentState.issued
        assert Ticket.query(db_sess=db_session).count() == 3 and len(mail.messages) == 1
        if offset == 4:
            job.state = JobState.failed
            job.lastErrorCode = observed.errorCode = "payment_refunded"
            db_session.commit()
        db_session.rollback()
    assert f"sales_bank_notification order_id={case.payment.order_id} attempt=1 job_id=" in caplog.text
    assert "sales_bank_status" in caplog.text and "refunded_kopecks=100" in caplog.text
    assert "state=failed" not in caplog.text and bank_id not in caplog.text and merchant not in caplog.text


def test_failed_reconciliation_after_issue_is_visible_in_admin_search(
    app: Flask, db_session: Session, worker_case: WorkerCase, renderer, monkeypatch,
):
    from services.sales.payments import signal_payment

    case = worker_case
    _start(case.payment)
    attempt = _attempt(db_session, case.payment)
    merchant, bank_id = attempt.merchantOrderId, attempt.bankOrderId
    db_session.rollback()
    _delivery_config(app, case, monkeypatch)
    case.payment.gateway.pay(merchant)
    case.instant = NOW + timedelta(minutes=1)
    assert case.run().failed == 0
    assert not admin.find_orders(case.payment.order_ref, attention_only=True)
    case.instant += timedelta(minutes=1)
    assert signal_payment(bank_id)
    case.payment.gateway.status_error = "bank_unavailable"
    assert case.run(max_attempts=1).failed == 1
    assert admin.find_orders(case.payment.order_ref, attention_only=True)
    details = admin.inspect_order(case.payment.order_id)
    assert details and "сверка не удалась" in details["guidance"]


def test_invalid_bank_reply_stays_failed_and_logs_order_and_safe_cause(db_session: Session, worker_case: WorkerCase, caplog):
    from services.sales.gateway import GatewayError

    case = worker_case
    _start(case.payment)
    case.instant = NOW + timedelta(seconds=30)

    def rejected(lookup):
        raise GatewayError("bank_invalid_response", detail="invalid_integer field=refundedAmount")

    case.payment.gateway.before_status = rejected
    report = case.run(max_jobs=1)
    assert report.failed == 1
    job, = report.jobs
    assert job.reference_id == case.payment.order_id and job.kind == "reconcile_payment" and job.result == "failed"
    assert job.code == "bank_invalid_response" and job.duration_ms >= 0
    assert _job(db_session, case).lastErrorCode == "bank_invalid_response"
    assert f"sales_bank_error order_id={case.payment.order_id} operation=status" in caplog.text
    assert "detail=invalid_integer field=refundedAmount" in caplog.text
    assert _attempt(db_session, case.payment).merchantOrderId not in caplog.text


def test_worker_expires_only_an_unstarted_hold(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    case.instant = NOW + timedelta(minutes=21)
    report = case.run(max_jobs=1)
    db_session.rollback()
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert report.processed == report.completed == 1
    assert order.reservationState == ReservationState.released and order.paymentState == PaymentState.closed
    assert order.paidAt is None and Ticket.query(db_sess=db_session).count() == 0
    assert case.payment.gateway.register_calls == case.payment.gateway.status_calls == []


def test_expiry_keeps_unknown_payment_held_and_does_not_revive_exhausted_reconciliation(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    _start(case.payment)
    case.payment.gateway.status_error = "bank_timeout"
    case.instant = NOW + timedelta(seconds=30)
    assert case.run(max_jobs=1, max_attempts=1).failed == 1
    failed = _job_fact(_job(db_session, case))
    assert failed[1] == JobState.failed and failed[5] == "bank_timeout"
    db_session.rollback()

    case.instant = NOW + timedelta(minutes=21)
    assert case.run(max_jobs=1).completed == 1
    assert _job_fact(_job(db_session, case)) == failed
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert order.paymentState == PaymentState.unknown and order.reservationState == ReservationState.held
    assert order.paidAt is None and Ticket.query(db_sess=db_session).count() == 0
    assert len(case.payment.gateway.status_calls) == 1


@pytest.mark.parametrize("previous_signal", ["missing", "completed", "failed"])
def test_worker_heals_missing_reconciliation_without_resetting_failed_jobs(
    db_session: Session, worker_case: WorkerCase, previous_signal: str,
):
    case = worker_case
    _start(case.payment)
    job = _job(db_session, case)
    job_id = job.id
    if previous_signal == "missing":
        db_session.execute(delete(BackgroundJob).where(BackgroundJob.id == job_id))
    else:
        lease = BackgroundJob.claim(now=NOW, kinds=(JobKind.reconcile_payment,), db_sess=db_session)
        assert lease is not None
        if previous_signal == "failed":
            assert BackgroundJob.fail(lease, now=NOW, error_code="bank_retries_exhausted", db_sess=db_session)
        else:
            assert BackgroundJob.complete(lease, now=NOW, db_sess=db_session)
    db_session.commit()
    before = _job_fact(_job(db_session, case)) if previous_signal != "missing" else None
    db_session.rollback()

    case.instant = NOW + timedelta(seconds=30)
    report = case.run(max_jobs=1)
    healed = _job(db_session, case)
    if previous_signal == "failed":
        assert _job_fact(healed) == before and case.payment.gateway.status_calls == []
    else:
        assert report.recovered >= 1 and report.deferred == 1
        assert healed.state == JobState.ready and healed.attempts == 0 and healed.lastErrorCode is None
        assert healed.runAfter == NOW + timedelta(seconds=60) and len(case.payment.gateway.status_calls) == 1


def test_callback_and_payment_replay_cannot_bypass_per_order_poll_cooldown(
    client, db_session: Session, worker_case: WorkerCase,
):
    case = worker_case
    started = _start(case.payment)
    bank_id = _attempt(db_session, case.payment).bankOrderId
    db_session.rollback()
    case.instant = NOW + timedelta(seconds=30)
    assert case.run(max_jobs=1, max_attempts=2).deferred == 1
    assert len(case.payment.gateway.status_calls) == 1

    case.instant = NOW + timedelta(seconds=31)
    assert client.get("/api/public/sales/v1/payment-notifications", query_string={"mdOrder": bank_id}).status_code == 200
    assert case.run(max_jobs=1, max_attempts=2).deferred == 1
    assert len(case.payment.gateway.status_calls) == 1
    assert _job(db_session, case).runAfter == NOW + timedelta(seconds=60)
    db_session.rollback()

    case.instant = NOW + timedelta(seconds=32)
    assert _start(case.payment, now=case.instant) == {**started, "paymentUrl": None}
    assert case.run(max_jobs=1, max_attempts=2).deferred == 1
    assert len(case.payment.gateway.status_calls) == 1
    for offset in (60, 90, 120, 150):
        case.instant = NOW + timedelta(seconds=offset)
        assert case.run(max_jobs=1, max_attempts=2).deferred == 1
        pending = _job(db_session, case)
        assert pending.state == JobState.ready and pending.attempts == 0 and pending.lastErrorCode is None
        db_session.rollback()
    assert len(case.payment.gateway.status_calls) == 5


def test_callback_during_late_poll_interrupts_hourly_backoff(db_session: Session, worker_case: WorkerCase):
    from services.sales.payments import signal_payment

    case = worker_case
    _start(case.payment)
    bank_id = _attempt(db_session, case.payment).bankOrderId
    db_session.rollback()
    case.instant = NOW + timedelta(hours=1)
    case.payment.gateway.before_status = lambda _: signal_payment(bank_id, now=case.instant)
    case.run(max_jobs=20)
    assert len(case.payment.gateway.status_calls) == 1
    assert _job(db_session, case).runAfter == case.instant + timedelta(seconds=30)
    db_session.rollback()
    case.payment.gateway.before_status = None
    case.instant += timedelta(seconds=1)
    assert signal_payment(bank_id, now=case.instant)
    case.run()
    assert len(case.payment.gateway.status_calls) == 1
    assert _job(db_session, case).runAfter == case.instant + timedelta(seconds=29)
    db_session.rollback()
    case.instant += timedelta(seconds=29)
    case.run()
    assert len(case.payment.gateway.status_calls) == 2
    assert _job(db_session, case).runAfter == case.instant + timedelta(hours=1)
    details = admin.inspect_order(case.payment.order_id)
    assert details and "40 мин назад" in str(details["guidance"])


def test_bank_errors_exhaust_the_failure_budget_even_when_retry_interval_is_shorter_than_poll_cooldown(
    db_session: Session, worker_case: WorkerCase,
):
    case = worker_case
    _start(case.payment)
    case.payment.gateway.status_error = "bank_timeout"
    case.instant = NOW + timedelta(seconds=30)
    for _ in range(5):
        case.run(max_jobs=1, max_attempts=2, retry_base_seconds=5, retry_max_seconds=60)
        job = _job(db_session, case)
        assert job.attempts >= 1 and job.lastErrorCode == "bank_timeout"
        if job.state == JobState.failed:
            break
        case.instant = job.runAfter
        db_session.rollback()
    else:
        pytest.fail("Repeated bank failures did not exhaust the bounded retry budget")
    assert job.state == JobState.failed and job.attempts == 2
    assert len(case.payment.gateway.status_calls) == 2
    db_session.rollback()
    case.instant += timedelta(hours=1)
    case.run()
    assert _job(db_session, case).state == JobState.failed and len(case.payment.gateway.status_calls) == 2


def test_crash_after_recorded_bank_failure_preserves_retry_streak_while_reclaimed_job_waits_for_cooldown(
    db_session: Session, worker_case: WorkerCase, monkeypatch,
):
    case = worker_case
    _start(case.payment)
    case.payment.gateway.status_error = "bank_timeout"
    case.instant = NOW + timedelta(seconds=30)
    original_factory = session_factory.create_session
    injection = {"raised": False}

    def unreliable_factory():
        session = original_factory()
        original_commit = session.commit
        mutation = {"retry": False}

        def before_flush(flushing_session, flush_context, instances):
            mutation["retry"] = mutation["retry"] or any(
                isinstance(record, BackgroundJob) and record.kind == JobKind.reconcile_payment
                and record.referenceId == case.payment.order_id and record.state == JobState.ready
                and record.lastErrorCode == "bank_timeout" for record in flushing_session.dirty
            )

        sql_event.listen(session, "before_flush", before_flush)

        def commit():
            if mutation["retry"] and not injection["raised"]:
                injection["raised"] = True
                raise RuntimeError("Simulated worker crash before queue retry commit")
            return original_commit()

        session.commit = commit
        return session

    limits = dict(max_jobs=1, max_attempts=2, budget_seconds=1, lease_seconds=10)
    with monkeypatch.context() as patch:
        patch.setattr(session_factory, "create_session", unreliable_factory)
        with pytest.raises(RuntimeError, match="Simulated worker crash"):
            case.run(**limits)
    assert injection["raised"] and len(case.payment.gateway.status_calls) == 1
    leased = _job(db_session, case)
    assert leased.state == JobState.leased and leased.attempts == 1
    case.instant = leased.leaseUntil
    db_session.rollback()

    assert case.run(**limits).deferred == 1
    waiting = _job(db_session, case)
    assert waiting.state == JobState.ready and waiting.attempts == 1 and waiting.lastErrorCode == "bank_timeout"
    assert waiting.runAfter == NOW + timedelta(seconds=60)
    assert len(case.payment.gateway.status_calls) == 1
    db_session.rollback()
    case.instant = NOW + timedelta(seconds=60)
    assert case.run(**limits).failed == 1
    assert _job(db_session, case).attempts == 2 and len(case.payment.gateway.status_calls) == 2


@pytest.mark.parametrize("exhausted", [False, True])
def test_repeated_authenticated_paid_status_preserves_issuance_backoff_and_exhaustion(
    client, db_session: Session, worker_case: WorkerCase, exhausted: bool,
):
    case = worker_case
    _start(case.payment)
    attempt = _attempt(db_session, case.payment)
    merchant_id, bank_id = attempt.merchantOrderId, attempt.bankOrderId
    db_session.rollback()
    case.payment.gateway.pay(merchant_id)
    case.instant = NOW + timedelta(seconds=30)
    assert case.run(max_jobs=1).completed == 1
    lease = BackgroundJob.claim(now=case.instant, kinds=(JobKind.issue_order,), db_sess=db_session)
    assert lease is not None
    if exhausted:
        assert BackgroundJob.fail(lease, now=case.instant, error_code="fulfillment_database_unavailable", db_sess=db_session)
    else:
        assert BackgroundJob.retry(
            lease, now=case.instant, retry_after=120, error_code="fulfillment_database_unavailable", db_sess=db_session,
        )
    db_session.commit()
    before = _job_fact(_job(db_session, case, JobKind.issue_order))
    db_session.rollback()

    case.instant = NOW + timedelta(seconds=60)
    assert client.get("/api/public/sales/v1/payment-notifications", query_string={"mdOrder": bank_id}).status_code == 200
    assert case.run(max_jobs=1).completed == 1
    after = _job_fact(_job(db_session, case, JobKind.issue_order))
    assert len(case.payment.gateway.status_calls) == 2
    if exhausted:
        assert after == before
    else:
        assert after[1] == before[1] == JobState.ready and after[2] == before[2] + 1
        assert after[3:6] == before[3:6]
    assert Ticket.query(db_sess=db_session).count() == 0


def test_paid_issuance_has_priority_over_another_ready_reconciliation(db_session: Session, worker_case: WorkerCase):
    from services.sales.payments import reconcile_order_payment

    case = worker_case
    _start(case.payment)
    merchant_id = _attempt(db_session, case.payment).merchantOrderId
    db_session.rollback()
    case.payment.gateway.pay(merchant_id)
    case.instant = NOW + timedelta(seconds=30)
    assert reconcile_order_payment(case.payment.order_id, gateway=case.payment.gateway).reconciliation_done
    other = BackgroundJob.enqueue(JobKind.reconcile_payment, case.payment.order_id + 1000, now=case.instant, db_sess=db_session)
    other_id = other.id
    db_session.commit()

    report = case.run(max_jobs=1)
    db_session.rollback()
    assert report.processed == report.completed == 1
    assert Order.get(case.payment.order_id, db_sess=db_session).fulfillmentState == FulfillmentState.issued
    assert Ticket.query(db_sess=db_session).count() == 3
    assert BackgroundJob.get(other_id, db_sess=db_session).state == JobState.ready
    assert len(case.payment.gateway.status_calls) == 1


def test_worker_stops_after_max_jobs_and_leaves_remaining_work_ready(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    for reference in range(1001, 1004):
        BackgroundJob.enqueue(JobKind.reconcile_payment, reference, now=NOW, db_sess=db_session)
    db_session.commit()
    report = case.run(max_jobs=2)
    db_session.rollback()
    jobs = BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment).order_by(BackgroundJob.referenceId).all()
    assert report.processed == report.completed == 2
    assert [job.state for job in jobs] == [JobState.done, JobState.done, JobState.ready]
    assert jobs[-1].attempts == 0 and case.payment.gateway.status_calls == []


@pytest.mark.parametrize("max_jobs", [1, 20])
def test_repeating_healthy_polls_cannot_starve_ready_catalog_and_mail(
    app: Flask, db_session: Session, tmp_path, monkeypatch, max_jobs: int,
):
    import data.sales.jobs as jobs

    instant = [NOW]
    calls: list[JobKind] = []
    monkeypatch.setattr(worker, "get_datetime_utc", lambda: instant[0])
    monkeypatch.setattr(jobs, "get_datetime_utc", lambda: instant[0])
    monkeypatch.setattr(worker, "_missing_jobs", lambda limit: 0)

    def execute(lease, config, sales):
        calls.append(lease.kind)
        return worker._JobResult(done=lease.kind != JobKind.reconcile_payment, retry_after=30)

    monkeypatch.setattr(worker, "_execute", execute)
    for reference in range(1001, 1021):
        BackgroundJob.enqueue(JobKind.reconcile_payment, reference, now=NOW, db_sess=db_session)
    BackgroundJob.enqueue(JobKind.publish_catalog, 2001, now=NOW, db_sess=db_session)
    BackgroundJob.enqueue(JobKind.deliver_order, 2002, now=NOW, db_sess=db_session)
    db_session.commit()
    with app.app_context():
        for minute in range((22 + max_jobs - 1) // max_jobs):
            instant[0] = NOW + timedelta(minutes=minute)
            report = run_worker(config=WorkerConfig(max_jobs=max_jobs), sales_config=SalesConfig(private_dir=tmp_path / "private"))
            assert report.failed == report.lost_leases == 0
    assert calls.count(JobKind.publish_catalog) == calls.count(JobKind.deliver_order) == 1
    assert calls.count(JobKind.reconcile_payment) >= 20


def test_budget_expiry_during_bank_io_prevents_admitting_another_job(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    _start(case.payment)
    merchant_id = _attempt(db_session, case.payment).merchantOrderId
    db_session.rollback()
    case.payment.gateway.pay(merchant_id)
    case.instant = NOW + timedelta(seconds=30)

    def slow_status(lookup):
        case.elapsed = 41

    case.payment.gateway.before_status = slow_status
    report = case.run()
    assert report.processed == report.completed == 1
    pending = _job(db_session, case, JobKind.issue_order)
    assert pending.state == JobState.ready and pending.attempts == 0
    assert Ticket.query(db_sess=db_session).count() == 0
    db_session.rollback()
    case.payment.gateway.before_status = None
    case.elapsed = 0
    assert case.run(max_jobs=1).completed == 1
    db_session.rollback()
    assert Ticket.query(db_sess=db_session).count() == 3


def test_busy_process_lock_yields_without_claiming_jobs(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    _start(case.payment)
    before = _job_fact(_job(db_session, case))
    db_session.rollback()
    with try_file_lock(case.sales.private_dir / "worker.lock") as acquired:
        assert acquired
        report = case.run()
    assert report.busy and report.processed == report.recovered == report.cleaned == 0
    assert _job_fact(_job(db_session, case)) == before
    assert case.payment.gateway.status_calls == []


def test_spool_cleanup_runs_without_delivery_work_and_respects_its_batch_limit(
    app: Flask, worker_case: WorkerCase, monkeypatch,
):
    case = worker_case
    config, _ = _delivery_config(app, case, monkeypatch)
    for identifier in (1001, 1002):
        store_spooled_png(identifier, "a" * 64, b"\x89PNG\r\n\x1a\nfixture", now=NOW - timedelta(days=2), config=config.spool)
    directory = config.spool.private_dir / "ticket-spool"
    assert len(list(directory.glob("*.spool"))) == 2
    assert case.run(max_jobs=1, cleanup_limit=1).cleaned == 1
    assert len(list(directory.glob("*.spool"))) == 1
    assert case.run(max_jobs=1, cleanup_limit=1).cleaned == 1
    assert list(directory.glob("*.spool")) == []


@pytest.mark.parametrize("service", ["gateway", "mail"])
def test_production_worker_rejects_testing_only_services(
    app: Flask, db_session: Session, worker_case: WorkerCase, renderer, monkeypatch, service: str,
):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment

    case = worker_case
    _start(case.payment)
    case.instant = NOW + timedelta(seconds=30)
    _, mail = _delivery_config(app, case, monkeypatch)
    if service == "mail":
        merchant_id = _attempt(db_session, case.payment).merchantOrderId
        db_session.rollback()
        case.payment.gateway.pay(merchant_id)
        assert reconcile_order_payment(case.payment.order_id, gateway=case.payment.gateway).reconciliation_done
        assert issue_order(case.payment.order_id).issued
        db_session.execute(delete(BackgroundJob).where(BackgroundJob.kind.in_(
            (JobKind.reconcile_payment, JobKind.publish_catalog, JobKind.issue_order),
        )))
        db_session.commit()
        case.sales = replace(case.sales, catalog_dir=None)
    monkeypatch.setitem(app.config, "TESTING", False)
    report = case.run(max_jobs=1)
    expected = "payment_unavailable" if service == "gateway" else "delivery_unavailable"
    kind = JobKind.reconcile_payment if service == "gateway" else JobKind.deliver_order
    assert report.processed == report.deferred == 1
    assert _job(db_session, case, kind).lastErrorCode == expected
    assert len(case.payment.gateway.status_calls) == (0 if service == "gateway" else 1)
    assert mail.messages == [] and renderer.calls == []


def test_explicit_cli_retry_requeues_work_without_changing_payment_facts(
    app: Flask, db_session: Session, worker_case: WorkerCase, monkeypatch, capsys,
):
    from scripts.sales_worker import main

    case = worker_case
    _start(case.payment)
    case.payment.gateway.status_error = "bank_timeout"
    case.instant = NOW + timedelta(seconds=30)
    assert case.run(max_jobs=1, max_attempts=1).failed == 1
    job = _job(db_session, case)
    job_id, generation = job.id, job.generation
    order = Order.get(case.payment.order_id, db_sess=db_session)
    order.fulfillmentState = FulfillmentState.manual_review
    order.attentionCode = "payment_manual_review"
    db_session.commit()
    before = _financial_state(db_session, case.payment)
    db_session.rollback()
    runtime = ModuleType("application")

    def create_application(*, register_routes):
        assert not register_routes
        return app

    runtime.create_application = create_application
    monkeypatch.setitem(sys.modules, "application", runtime)
    capsys.readouterr()

    assert admin.list_jobs(job_id=job_id)[0]["generation"] == generation
    assert not admin.retry_job(job_id, failed_generation=generation + 1)
    assert main(["retry", str(job_id)]) == 0
    assert not admin.retry_job(job_id, failed_generation=generation)
    assert json.loads(capsys.readouterr().out) == {"queued": True}
    assert _financial_state(db_session, case.payment) == before
    queued = _job(db_session, case)
    assert queued.state == JobState.ready and queued.attempts == 0 and queued.lastErrorCode is None
    assert queued.generation == generation + 1 and len(case.payment.gateway.status_calls) == 1
    diagnostic = json.dumps(admin.list_jobs(problem_only=False))
    assert case.payment.access_token not in diagnostic and "buyer@example.test" not in diagnostic
    db_session.rollback()
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert order.paidAt is None and order.fulfillmentState == FulfillmentState.manual_review
    assert Ticket.query(db_sess=db_session).count() == 0


@pytest.mark.parametrize("unavailable_store", ["mail_spool", "catalog_cursor"])
def test_broken_maintenance_storage_does_not_block_already_confirmed_paid_issuance(
    app: Flask, db_session: Session, worker_case: WorkerCase, monkeypatch, unavailable_store: str,
):
    from services.sales.payments import reconcile_order_payment

    case = worker_case
    case.sales = replace(case.sales, private_dir=case.sales.private_dir / "maintenance-failure")
    _start(case.payment)
    merchant_id = _attempt(db_session, case.payment).merchantOrderId
    db_session.rollback()
    case.payment.gateway.pay(merchant_id)
    case.instant = NOW + timedelta(seconds=30)
    assert reconcile_order_payment(case.payment.order_id, gateway=case.payment.gateway).reconciliation_done
    paid = _attempt(db_session, case.payment)
    financial_fact = paid.bankOrderId, paid.paidAmountKopecks, paid.refundedAmountKopecks
    db_session.rollback()
    _, mail = _delivery_config(app, case, monkeypatch)

    # A file occupying a directory produces a real SpoolError/OSError before
    # queue consumption, without replacing the maintenance implementation.
    blocked = case.sales.private_dir / ("ticket-spool" if unavailable_store == "mail_spool" else "catalog-recovery")
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("unavailable test directory", encoding="utf-8")

    report = case.run(max_jobs=1)
    db_session.rollback()
    order = Order.get(case.payment.order_id, db_sess=db_session)
    assert report.processed == report.completed == 1 and report.failed == report.lost_leases == 0
    assert order.paidAt == order.issuedAt == case.instant
    assert order.reservationState == ReservationState.consumed and order.fulfillmentState == FulfillmentState.issued
    assert Ticket.query(db_sess=db_session).count() == 3 and mail.messages == []
    paid = _attempt(db_session, case.payment)
    assert (paid.bankOrderId, paid.paidAmountKopecks, paid.refundedAmountKopecks) == financial_fact
    assert len(case.payment.gateway.register_calls) == len(case.payment.gateway.status_calls) == 1


def test_worker_removes_expired_rate_buckets_in_bounded_batches_and_keeps_live_rows(db_session: Session, worker_case: WorkerCase):
    case = worker_case
    expired_keys = tuple(identifier.to_bytes(32, "big") for identifier in (1001, 1002, 1003))
    for key, offset in zip(expired_keys, (-60, -1, 0)):
        assert RateLimitBucket.increment(key, 2, expires_at=NOW + timedelta(seconds=offset), db_sess=db_session) == 1
    live_key = (1004).to_bytes(32, "big")
    assert RateLimitBucket.increment(live_key, 2, expires_at=NOW + timedelta(seconds=1), db_sess=db_session) == 1
    db_session.commit()

    assert case.run(max_jobs=1, cleanup_limit=2).rate_buckets_cleaned == 2
    db_session.rollback()
    remaining = RateLimitBucket.query(db_sess=db_session).order_by(RateLimitBucket.expiresAt).all()
    assert [row.bucketKey for row in remaining] == [expired_keys[-1], live_key]
    assert remaining[-1].count == 1 and remaining[-1].expiresAt == NOW + timedelta(seconds=1)
    db_session.rollback()

    assert case.run(max_jobs=1, cleanup_limit=2).rate_buckets_cleaned == 1
    db_session.rollback()
    live = RateLimitBucket.query(db_sess=db_session).one()
    assert live.bucketKey == live_key and live.count == 1 and live.expiresAt == NOW + timedelta(seconds=1)
    assert case.payment.gateway.register_calls == case.payment.gateway.status_calls == []


def test_worker_rate_cleanup_cannot_reopen_a_saturated_request_window(app: Flask, db_session: Session, worker_case: WorkerCase):
    from services.sales.http import SalesRateLimitError, check_sales_rate_limit

    case = worker_case
    with app.test_request_context(environ_base={"REMOTE_ADDR": "198.51.100.22"}):
        for _ in range(2):
            check_sales_rate_limit("status", 2, now=case.instant)
        for _ in range(3):
            with pytest.raises(SalesRateLimitError) as limited:
                check_sales_rate_limit("status", 2, now=case.instant)
            assert limited.value.status == 429 and limited.value.retry_after == 60
    db_session.rollback()
    active = RateLimitBucket.query(db_sess=db_session).one()
    active_fact = active.id, active.bucketKey, active.count, active.expiresAt
    assert active.count == 3 and active.expiresAt > case.instant
    assert RateLimitBucket.increment((2001).to_bytes(32, "big"), 2, expires_at=NOW, db_sess=db_session) == 1
    db_session.commit()

    assert case.run(max_jobs=1, cleanup_limit=1).rate_buckets_cleaned == 1
    db_session.rollback()
    active = RateLimitBucket.query(db_sess=db_session).one()
    assert (active.id, active.bucketKey, active.count, active.expiresAt) == active_fact
    db_session.rollback()
    with app.test_request_context(environ_base={"REMOTE_ADDR": "198.51.100.22"}):
        with pytest.raises(SalesRateLimitError):
            check_sales_rate_limit("status", 2, now=case.instant)
        check_sales_rate_limit("status", 2, now=case.instant + timedelta(minutes=1))
    db_session.rollback()
    old_window = RateLimitBucket.query(db_sess=db_session).filter_by(bucketKey=active_fact[1]).one()
    assert old_window.count == 3 and old_window.expiresAt == active_fact[3]
    assert sorted(row.count for row in RateLimitBucket.query(db_sess=db_session).all()) == [1, 3]
