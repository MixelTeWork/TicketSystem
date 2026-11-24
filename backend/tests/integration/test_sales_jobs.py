from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from data.background_job import BackgroundJob, JobKind, JobState
from data.rate_limit_bucket import RateLimitBucket

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

NOW = datetime(2026, 11, 19, 12)


def test_enqueue_rolls_back_with_the_business_transaction(db_session: Session):
    BackgroundJob.enqueue(JobKind.expire_order, 10, now=NOW, db_sess=db_session)
    assert db_session.query(BackgroundJob).count() == 1

    db_session.rollback()

    assert db_session.query(BackgroundJob).count() == 0


def test_coalescing_keeps_one_job_and_the_earliest_due_time(db_session: Session):
    later = NOW + timedelta(minutes=20)
    original = BackgroundJob.enqueue(JobKind.publish_catalog, 10, now=NOW, run_after=later, db_sess=db_session)
    original_id = original.id
    assert original.generation == 1
    db_session.commit()

    # Keep an already loaded instance to exercise refresh after a native upsert.
    original = BackgroundJob.get(original_id, db_sess=db_session)
    assert original is not None
    sooner = NOW + timedelta(minutes=5)
    coalesced = BackgroundJob.enqueue(JobKind.publish_catalog, 10, now=NOW, run_after=sooner, db_sess=db_session)
    assert coalesced is original
    assert coalesced.generation == 2
    assert coalesced.runAfter == sooner
    assert BackgroundJob.enqueue(JobKind.publish_catalog, 10, now=NOW, run_after=later, db_sess=db_session).runAfter == sooner
    assert db_session.query(BackgroundJob).count() == 1


def test_rolled_back_coalescing_does_not_change_the_committed_signal(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.publish_catalog, 11, now=NOW, db_sess=db_session)
    job_id = job.id
    db_session.commit()
    BackgroundJob.enqueue(JobKind.publish_catalog, 11, now=NOW + timedelta(seconds=1), db_sess=db_session)
    db_session.rollback()

    restored = BackgroundJob.get(job_id, db_sess=db_session)
    assert restored is not None
    assert restored.generation == 1
    assert restored.updatedAt == NOW


def test_different_job_kinds_do_not_coalesce(db_session: Session):
    catalog = BackgroundJob.enqueue(JobKind.publish_catalog, 11, now=NOW, db_sess=db_session)
    expiry = BackgroundJob.enqueue(JobKind.expire_order, 11, now=NOW, db_sess=db_session)

    assert catalog.id != expiry.id
    assert db_session.query(BackgroundJob).count() == 2


def test_claim_respects_due_time_and_kind_filter(db_session: Session):
    BackgroundJob.enqueue(JobKind.expire_order, 1, now=NOW, run_after=NOW + timedelta(minutes=20), db_sess=db_session)
    catalog = BackgroundJob.enqueue(JobKind.publish_catalog, 1, now=NOW, db_sess=db_session)
    assert BackgroundJob.claim(now=NOW, kinds=(JobKind.expire_order,), db_sess=db_session) is None
    lease = BackgroundJob.claim(now=NOW, kinds=(JobKind.publish_catalog,), db_sess=db_session)

    assert lease is not None
    assert lease.job_id == catalog.id
    assert lease.kind == JobKind.publish_catalog
    assert lease.reference_id == 1
    assert lease.lease_until == NOW + timedelta(seconds=120)
    assert BackgroundJob.claim(now=NOW, db_sess=db_session) is None


def test_completed_job_can_be_scheduled_for_a_new_future_deadline(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.expire_order, 1, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    db_session.commit()
    assert BackgroundJob.complete(lease, now=NOW + timedelta(seconds=1), db_sess=db_session)
    db_session.commit()

    future = NOW + timedelta(hours=1)
    queued = BackgroundJob.enqueue(JobKind.expire_order, 1, now=NOW + timedelta(seconds=2), run_after=future, db_sess=db_session)

    assert queued.id == job.id
    assert queued.generation == 2
    assert queued.state == JobState.ready
    assert queued.runAfter == future
    assert queued.attempts == 0
    assert queued.leaseToken is None
    assert BackgroundJob.claim(now=NOW + timedelta(minutes=30), db_sess=db_session) is None


def test_rollback_of_claim_leaves_work_available(db_session: Session):
    BackgroundJob.enqueue(JobKind.publish_catalog, 12, now=NOW, db_sess=db_session)
    db_session.commit()
    first = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert first is not None
    db_session.rollback()

    second = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert second is not None
    assert second.job_id == first.job_id
    assert second.token != first.token


def test_expired_lease_is_reclaimed_and_old_worker_is_fenced(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.issue_order, 20, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, lease_seconds=10, db_sess=db_session)
    assert first is not None
    db_session.commit()
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=9), db_sess=db_session) is None
    assert not BackgroundJob.complete(first, now=NOW + timedelta(seconds=10), db_sess=db_session)
    second = BackgroundJob.claim(now=NOW + timedelta(seconds=10), db_sess=db_session)
    assert second is not None
    db_session.commit()

    assert second.job_id == first.job_id
    assert second.token != first.token
    assert not BackgroundJob.complete(first, now=NOW + timedelta(seconds=11), db_sess=db_session)
    assert not BackgroundJob.retry(first, now=NOW + timedelta(seconds=11), retry_after=10, error_code="smtp_failed", db_sess=db_session)
    assert BackgroundJob.complete(second, now=NOW + timedelta(seconds=11), db_sess=db_session)
    assert BackgroundJob.get(job.id, db_sess=db_session).state == JobState.done


def test_wrong_lease_token_or_generation_cannot_acknowledge_work(db_session: Session):
    BackgroundJob.enqueue(JobKind.publish_catalog, 3, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    assert not BackgroundJob.complete(replace(lease, token="wrong"), now=NOW, db_sess=db_session)
    assert not BackgroundJob.complete(replace(lease, generation=lease.generation + 1), now=NOW, db_sess=db_session)
    assert BackgroundJob.complete(lease, now=NOW, db_sess=db_session)


@pytest.mark.parametrize("finish", ["complete", "retry"])
def test_signal_arriving_during_a_lease_survives_old_worker_completion(db_session: Session, finish: str):
    job = BackgroundJob.enqueue(JobKind.publish_catalog, 3, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert first is not None
    db_session.commit()
    queued = BackgroundJob.enqueue(JobKind.publish_catalog, 3, now=NOW + timedelta(seconds=1), db_sess=db_session)
    assert queued.state == JobState.leased
    assert queued.leaseToken == first.token
    assert queued.generation == first.generation + 1
    db_session.commit()

    if finish == "complete":
        assert BackgroundJob.complete(first, now=NOW + timedelta(seconds=2), db_sess=db_session)
    else:
        assert BackgroundJob.retry(first, now=NOW + timedelta(seconds=2), retry_after=600, error_code="publish_failed", db_sess=db_session)
    db_session.commit()

    pending = BackgroundJob.get(job.id, db_sess=db_session)
    assert pending.state == JobState.ready
    assert pending.leaseToken is None
    second = BackgroundJob.claim(now=NOW + timedelta(seconds=2), db_sess=db_session)
    assert second is not None
    assert second.generation == first.generation + 1
    assert second.token != first.token
    assert not BackgroundJob.complete(first, now=NOW + timedelta(seconds=3), db_sess=db_session)
    assert BackgroundJob.complete(second, now=NOW + timedelta(seconds=3), db_sess=db_session)


def test_retry_waits_until_backoff_and_records_only_a_safe_code(db_session: Session):
    job = BackgroundJob.enqueue(JobKind.deliver_order, 4, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert first is not None
    assert BackgroundJob.retry(first, now=NOW + timedelta(seconds=1), retry_after=30, error_code="smtp_unavailable", db_sess=db_session)
    db_session.commit()

    pending = BackgroundJob.get(job.id, db_sess=db_session)
    assert pending.lastErrorCode == "smtp_unavailable"
    assert BackgroundJob.claim(now=NOW + timedelta(seconds=30), db_sess=db_session) is None
    retry = BackgroundJob.claim(now=NOW + timedelta(seconds=31), db_sess=db_session)
    assert retry is not None
    assert BackgroundJob.get(job.id, db_sess=db_session).attempts == 2
    assert BackgroundJob.complete(retry, now=NOW + timedelta(seconds=32), db_sess=db_session)
    assert BackgroundJob.get(job.id, db_sess=db_session).lastErrorCode is None


@pytest.mark.parametrize("delay,code", [(0, "failed"), (True, "failed"), (1, "buyer@example.test"), (1, "trace\nsecret"), (1, "x" * 65)])
def test_retry_refuses_unbounded_or_sensitive_error_text(db_session: Session, delay: int, code: str):
    BackgroundJob.enqueue(JobKind.deliver_order, 4, now=NOW, db_sess=db_session)
    lease = BackgroundJob.claim(now=NOW, db_sess=db_session)
    assert lease is not None
    with pytest.raises(ValueError):
        BackgroundJob.retry(lease, now=NOW, retry_after=delay, error_code=code, db_sess=db_session)
    assert BackgroundJob.complete(lease, now=NOW, db_sess=db_session)


def test_rate_count_is_atomic_saturated_and_refreshes_cached_rows(db_session: Session):
    key = bytes(range(32))
    expiry = NOW + timedelta(minutes=1)
    assert RateLimitBucket.increment(key, 2, expires_at=expiry, db_sess=db_session) == 1
    row = db_session.query(RateLimitBucket).one()
    for expected in (2, 3, 3, 3):
        assert RateLimitBucket.increment(key, 2, expires_at=expiry, db_sess=db_session) == expected
        assert row.count == expected
    assert row.expiresAt == expiry
    assert row.bucketKey == key
    assert db_session.query(RateLimitBucket).count() == 1


def test_rate_buckets_are_distinct_for_binary_keys_and_rollback(db_session: Session):
    expiry = NOW + timedelta(minutes=1)
    first, second = b"A" * 31 + b"\0", b"a" * 31 + b"\0"
    assert RateLimitBucket.increment(first, 2, expires_at=expiry, db_sess=db_session) == 1
    assert RateLimitBucket.increment(second, 2, expires_at=expiry, db_sess=db_session) == 1
    db_session.commit()
    assert RateLimitBucket.increment(first, 2, expires_at=expiry, db_sess=db_session) == 2
    db_session.rollback()
    assert db_session.query(RateLimitBucket).filter_by(bucketKey=first).one().count == 1
    assert db_session.query(RateLimitBucket).count() == 2


def test_timezone_inputs_are_persisted_as_utc(db_session: Session):
    local_now = NOW.replace(tzinfo=timezone(timedelta(hours=3)))
    job = BackgroundJob.enqueue(JobKind.publish_catalog, 9, now=local_now, db_sess=db_session)
    RateLimitBucket.increment(b"x" * 32, 2, expires_at=local_now, db_sess=db_session)

    assert job.createdAt == NOW - timedelta(hours=3)
    assert job.runAfter == NOW - timedelta(hours=3)
    assert db_session.query(RateLimitBucket).one().expiresAt == NOW - timedelta(hours=3)


@pytest.mark.parametrize("key,maximum", [(b"x" * 31, 1), (b"x" * 33, 1), (b"x" * 32, 0), (b"x" * 32, True)])
def test_invalid_rate_settings_do_not_write_a_bucket(db_session: Session, key: bytes, maximum: int):
    with pytest.raises(ValueError):
        RateLimitBucket.increment(key, maximum, expires_at=NOW, db_sess=db_session)
    assert db_session.query(RateLimitBucket).count() == 0


@pytest.mark.mysql
def test_mysql_claim_skips_another_workers_uncommitted_lease(app, db_session: Session):
    from bafser import db_session as session_factory

    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires real row locks and SKIP LOCKED")
    BackgroundJob.enqueue(JobKind.publish_catalog, 1, now=NOW, db_sess=db_session)
    BackgroundJob.enqueue(JobKind.publish_catalog, 2, now=NOW, db_sess=db_session)
    db_session.commit()

    with session_factory.create_session() as first, session_factory.create_session() as second:
        first_lease = BackgroundJob.claim(now=NOW, db_sess=first)
        assert first_lease is not None
        second_lease = BackgroundJob.claim(now=NOW, db_sess=second)
        assert second_lease is not None
        assert first_lease.job_id != second_lease.job_id
        assert {first_lease.reference_id, second_lease.reference_id} == {1, 2}
        second.commit()
        first.commit()
