from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event as sql_event
from test_order_payments import PaymentCase, _attempt, _start
from test_order_payments import payment_case as payment_case
from test_sales_commands import NOW
from test_sales_commands import sales_context as sales_context

from data.sales.jobs import BackgroundJob, JobKind, JobLease, JobState

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def _finish(lease: JobLease, operation: str, *, now: datetime | None, db_sess: Session) -> bool:
    if operation == "complete":
        return BackgroundJob.complete(lease, now=now, db_sess=db_sess)
    if operation == "retry":
        return BackgroundJob.retry(lease, now=now, retry_after=30, error_code="bank_unavailable", db_sess=db_sess)
    if operation == "defer":
        return BackgroundJob.defer(lease, now=now, retry_after=30, db_sess=db_sess)
    if operation == "postpone_retry":
        return BackgroundJob.postpone_retry(lease, now=now, retry_after=30, error_code="bank_unavailable", db_sess=db_sess)
    assert operation == "fail"
    return BackgroundJob.fail(lease, now=now, error_code="bank_retries_exhausted", db_sess=db_sess)


def _snapshot(job: BackgroundJob) -> tuple:
    return (
        job.state, job.generation, job.attempts, job.runAfter, job.lastErrorCode,
        job.leaseToken, job.leaseUntil, job.claimedGeneration, job.updatedAt,
    )


@pytest.mark.parametrize("producer", ["callback", "payment_replay"])
@pytest.mark.parametrize("exhausted", [False, True])
def test_untrusted_payment_signals_preserve_backoff_attempts_and_exhaustion(
    client, db_session: Session, payment_case: PaymentCase, monkeypatch, producer: str, exhausted: bool,
):
    import services.sales.payments as commands

    case = payment_case
    started = _start(case)
    bank_id = _attempt(db_session, case).bankOrderId
    lease = BackgroundJob.claim(now=NOW, kinds=(JobKind.reconcile_payment,), db_sess=db_session)
    assert lease is not None
    if exhausted:
        assert BackgroundJob.fail(lease, now=NOW + timedelta(seconds=1), error_code="bank_retries_exhausted", db_sess=db_session)
    else:
        assert BackgroundJob.retry(
            lease, now=NOW + timedelta(seconds=1), retry_after=60, error_code="bank_unavailable", db_sess=db_session,
        )
    db_session.commit()
    job = BackgroundJob.get(lease.job_id, db_sess=db_session)
    before = _snapshot(job)
    generation = job.generation
    db_session.rollback()
    monkeypatch.setattr(commands, "get_datetime_utc", lambda: NOW + timedelta(seconds=2))

    for signal_number in range(1, 4):
        if producer == "callback":
            response = client.get("/api/public/sales/v1/payment-notifications", query_string={"mdOrder": bank_id})
            assert response.status_code == 200
        else:
            assert _start(case, now=NOW + timedelta(seconds=2)) == {**started, "paymentUrl": None}
        db_session.rollback()
        job = BackgroundJob.get(lease.job_id, db_sess=db_session)
        assert job.attempts == 1
        assert job.lastErrorCode == before[4]
        assert job.runAfter == before[3]
        if exhausted:
            assert _snapshot(job) == before
        else:
            assert job.state == JobState.ready and job.generation == generation + signal_number
        assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment, referenceId=case.order_id).count() == 1
        db_session.rollback()

    assert BackgroundJob.claim(now=NOW + timedelta(seconds=60), kinds=(JobKind.reconcile_payment,), db_sess=db_session) is None
    next_lease = BackgroundJob.claim(now=NOW + timedelta(seconds=61), kinds=(JobKind.reconcile_payment,), db_sess=db_session)
    if exhausted:
        assert next_lease is None
    else:
        assert next_lease is not None and next_lease.generation == generation + 3
        assert BackgroundJob.get(lease.job_id, db_sess=db_session).attempts == 2
    assert len(case.gateway.register_calls) == 1 and case.gateway.status_calls == []


def test_retry_floor_survives_a_preserved_generation_arriving_during_the_lease(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.reconcile_payment, 10, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    db_session.commit()
    queued = BackgroundJob.enqueue(
        JobKind.reconcile_payment, 10, now=NOW + timedelta(seconds=1), preserve_retry=True, db_sess=db_session,
    )
    assert queued.generation == lease.generation + 1 and queued.attempts == 1
    assert queued.state == JobState.leased and queued.leaseToken == lease.token
    db_session.commit()

    assert BackgroundJob.retry(
        lease, now=NOW + timedelta(seconds=2), retry_after=60, error_code="bank_unavailable",
        preserve_delay=True, db_sess=db_session,
    )
    db_session.commit()
    pending = BackgroundJob.get(job.id, db_sess=db_session)
    assert pending.state == JobState.ready and pending.runAfter == NOW + timedelta(seconds=62)
    assert pending.attempts == 1 and pending.lastErrorCode == "bank_unavailable"
    assert pending.leaseToken is None and pending.leaseUntil is None and pending.claimedGeneration is None
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=61), db_sess=db_session) is None
    next_lease = BackgroundJob.claim(now=NOW + timedelta(seconds=62), db_sess=db_session)
    assert next_lease is not None and next_lease.generation == lease.generation + 1


def test_healthy_defer_resets_the_failure_streak_and_clears_the_error(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.reconcile_payment, 11, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert first is not None
    assert BackgroundJob.retry(first, now=NOW + timedelta(seconds=1), retry_after=5, error_code="bank_unavailable", db_sess=db_session)
    db_session.commit()
    second = BackgroundJob.claim(now=NOW + timedelta(seconds=6), db_sess=db_session)
    assert second is not None and BackgroundJob.get(job.id, db_sess=db_session).attempts == 2

    assert BackgroundJob.defer(second, now=NOW + timedelta(seconds=7), retry_after=30, db_sess=db_session)
    db_session.commit()
    pending = BackgroundJob.get(job.id, db_sess=db_session)
    assert pending.state == JobState.ready and pending.runAfter == NOW + timedelta(seconds=37)
    assert pending.attempts == 0 and pending.lastErrorCode is None
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=36), db_sess=db_session) is None
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=37), db_sess=db_session) is not None
    assert BackgroundJob.get(job.id, db_sess=db_session).attempts == 1


def test_trusted_enqueue_explicitly_restarts_a_failed_job_at_the_new_deadline(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.deliver_order, 12, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    assert BackgroundJob.fail(lease, now=NOW + timedelta(seconds=1), error_code="smtp_retries_exhausted", db_sess=db_session)
    db_session.commit()
    before = _snapshot(BackgroundJob.get(job.id, db_sess=db_session))
    hint = BackgroundJob.enqueue(JobKind.deliver_order, 12, now=NOW + timedelta(seconds=2), preserve_retry=True, db_sess=db_session)
    assert _snapshot(hint) == before
    db_session.commit()

    deadline = NOW + timedelta(minutes=10)
    queued = BackgroundJob.enqueue(JobKind.deliver_order, 12, now=NOW + timedelta(seconds=3), run_after=deadline, db_sess=db_session)
    db_session.commit()
    assert queued.id == job.id and queued.state == JobState.ready and queued.generation == lease.generation + 1
    assert queued.attempts == 0 and queued.lastErrorCode is None and queued.runAfter == deadline
    assert BackgroundJob.claim(now=deadline - timedelta(seconds=1), db_sess=db_session) is None
    restarted = BackgroundJob.claim(now=deadline, db_sess=db_session)
    assert restarted is not None and restarted.generation == lease.generation + 1


@pytest.mark.parametrize("trusted_intent", [False, True])
def test_exhaustion_discards_only_preserved_hints_and_keeps_a_trusted_new_intent(db_session: Session, trusted_intent: bool):
    job = BackgroundJob.enqueue(JobKind.deliver_order, 13, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    db_session.commit()
    BackgroundJob.enqueue(
        JobKind.deliver_order, 13, now=NOW + timedelta(seconds=1), preserve_retry=not trusted_intent, db_sess=db_session,
    )
    # A further untrusted hint must preserve the trusted reset when one exists.
    queued = BackgroundJob.enqueue(JobKind.deliver_order, 13, now=NOW + timedelta(seconds=2), preserve_retry=True, db_sess=db_session)
    assert queued.attempts == (0 if trusted_intent else 1)
    assert queued.generation == lease.generation + 2 and queued.leaseToken == lease.token
    db_session.commit()

    assert BackgroundJob.fail(lease, now=NOW + timedelta(seconds=3), error_code="smtp_retries_exhausted", db_sess=db_session)
    db_session.commit()
    pending = BackgroundJob.get(job.id, db_sess=db_session)
    assert pending.lastErrorCode == "smtp_retries_exhausted" and pending.leaseToken is None
    assert pending.state == (JobState.ready if trusted_intent else JobState.failed)
    replacement = BackgroundJob.claim(now=NOW + timedelta(seconds=3), db_sess=db_session)
    if trusted_intent:
        assert replacement is not None and replacement.generation == lease.generation + 2
        assert BackgroundJob.complete(replacement, now=NOW + timedelta(seconds=4), db_sess=db_session)
        assert BackgroundJob.get(job.id, db_sess=db_session).lastErrorCode is None
    else:
        assert replacement is None
        failed = _snapshot(pending)
        repeated = BackgroundJob.enqueue(JobKind.deliver_order, 13, now=NOW + timedelta(seconds=4), preserve_retry=True, db_sess=db_session)
        assert _snapshot(repeated) == failed


@pytest.mark.parametrize("operation", ["complete", "retry", "defer", "postpone_retry", "fail"])
def test_stale_lease_cannot_mutate_the_replacement_workers_job(db_session: Session, operation: str):
    job = BackgroundJob.enqueue(JobKind.deliver_order, 14, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, lease_seconds=10, db_sess=db_session)
    assert first is not None
    db_session.commit()
    second = BackgroundJob.claim(now=NOW + timedelta(seconds=10), db_sess=db_session)
    assert second is not None and second.token != first.token
    db_session.commit()
    before = _snapshot(BackgroundJob.get(job.id, db_sess=db_session))

    assert not _finish(first, operation, now=NOW + timedelta(seconds=11), db_sess=db_session)
    db_session.commit()
    assert _snapshot(BackgroundJob.get(job.id, db_sess=db_session)) == before
    assert BackgroundJob.complete(second, now=NOW + timedelta(seconds=11), db_sess=db_session)


def test_claim_starts_its_lease_after_the_current_job_read(db_session: Session, monkeypatch):
    import data.sales.jobs as jobs

    job = BackgroundJob.enqueue(JobKind.reconcile_payment, 15, now=NOW, db_sess=db_session)
    db_session.commit()
    clock = {"value": NOW, "reads": 0}
    monkeypatch.setattr(jobs, "get_datetime_utc", lambda: clock["value"])
    engine = db_session.get_bind()

    def after_current_read(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.lstrip().startswith("SELECT") and "BackgroundJob" in statement and "leaseToken" in statement:
            clock["reads"] += 1
            clock["value"] = NOW + timedelta(seconds=45)

    sql_event.listen(engine, "after_cursor_execute", after_current_read)
    try:
        lease = BackgroundJob.claim(lease_seconds=120, db_sess=db_session)
    finally:
        sql_event.remove(engine, "after_cursor_execute", after_current_read)
    assert clock["reads"] == 1 and lease is not None
    assert lease.lease_until == NOW + timedelta(seconds=165)
    db_session.commit()
    stored = BackgroundJob.get(job.id, db_sess=db_session)
    assert stored.leaseUntil == lease.lease_until and stored.updatedAt == NOW + timedelta(seconds=45)


@pytest.mark.parametrize("operation", ["complete", "retry", "defer", "postpone_retry", "fail"])
def test_finish_rechecks_expiry_after_the_current_job_read(db_session: Session, monkeypatch, operation: str):
    import data.sales.jobs as jobs

    job = BackgroundJob.enqueue(JobKind.deliver_order, 16, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, lease_seconds=10, db_sess=db_session)
    assert lease is not None
    db_session.commit()
    before = _snapshot(BackgroundJob.get(job.id, db_sess=db_session))
    clock = {"value": NOW + timedelta(seconds=9), "reads": 0}
    monkeypatch.setattr(jobs, "get_datetime_utc", lambda: clock["value"])
    engine = db_session.get_bind()

    def after_current_read(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.lstrip().startswith("SELECT") and "BackgroundJob" in statement and "leaseToken" in statement:
            clock["reads"] += 1
            clock["value"] = lease.lease_until

    sql_event.listen(engine, "after_cursor_execute", after_current_read)
    try:
        assert not _finish(lease, operation, now=None, db_sess=db_session)
    finally:
        sql_event.remove(engine, "after_cursor_execute", after_current_read)
    assert clock["reads"] == 1
    db_session.commit()
    assert _snapshot(BackgroundJob.get(job.id, db_sess=db_session)) == before


@pytest.mark.parametrize("operation", ["retry", "defer"])
def test_fractional_scheduling_rounds_up_and_persisted_lease_identity_rounds_down(db_session: Session, operation: str):
    job = BackgroundJob.enqueue(JobKind.reconcile_payment, 17, now=NOW + timedelta(microseconds=250000), db_sess=db_session)
    db_session.commit()
    coalesced = BackgroundJob.enqueue(JobKind.reconcile_payment, 17, now=NOW + timedelta(microseconds=750000), db_sess=db_session)
    assert coalesced.createdAt == NOW and coalesced.updatedAt == NOW
    db_session.commit()
    assert BackgroundJob.get(job.id, db_sess=db_session).runAfter == NOW + timedelta(seconds=1)
    assert BackgroundJob.claim(now=NOW + timedelta(microseconds=999999), db_sess=db_session) is None

    lease = BackgroundJob.claim(now=NOW + timedelta(seconds=1, microseconds=750000), lease_seconds=10, db_sess=db_session)
    assert lease is not None and lease.lease_until == NOW + timedelta(seconds=11)
    db_session.commit()
    stored = BackgroundJob.get(job.id, db_sess=db_session)
    assert stored.leaseUntil == lease.lease_until and stored.updatedAt == NOW + timedelta(seconds=1)

    assert _finish(lease, operation, now=NOW + timedelta(seconds=2, microseconds=750000), db_sess=db_session)
    db_session.commit()
    stored = BackgroundJob.get(job.id, db_sess=db_session)
    assert stored.runAfter == NOW + timedelta(seconds=33) and stored.updatedAt == NOW + timedelta(seconds=2)
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=32, microseconds=999999), db_sess=db_session) is None
    replacement = BackgroundJob.claim(now=NOW + timedelta(seconds=33, microseconds=900000), lease_seconds=10, db_sess=db_session)
    assert replacement is not None and replacement.lease_until == NOW + timedelta(seconds=43)
    db_session.commit()
    assert BackgroundJob.get(job.id, db_sess=db_session).leaseUntil == replacement.lease_until
    assert not BackgroundJob.complete(replacement, now=NOW + timedelta(seconds=43), db_sess=db_session)
