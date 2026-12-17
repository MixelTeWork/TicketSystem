from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from uuid import uuid4

from bafser import IdMixin, SqlAlchemyBase, get_datetime_utc
from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, and_, case, or_, select
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from data import Tables
from utils.dates import as_utc_naive


class JobKind(str, Enum):
    publish_catalog = "publish_catalog"
    expire_order = "expire_order"
    reconcile_payment = "reconcile_payment"
    issue_order = "issue_order"
    deliver_order = "deliver_order"


class JobState(str, Enum):
    ready = "ready"
    leased = "leased"
    done = "done"
    failed = "failed"


@dataclass(frozen=True)
class JobLease:
    job_id: int
    kind: JobKind
    reference_id: int
    token: str
    generation: int
    lease_until: datetime


def _clock(now: datetime | None) -> datetime:
    return as_utc_naive(now if now is not None else get_datetime_utc())


def _schedule(now: datetime) -> datetime:
    # DATETIME(0) must never round a retry backwards across its requested floor.
    return now.replace(microsecond=0) + timedelta(seconds=bool(now.microsecond))


class BackgroundJob(SqlAlchemyBase, IdMixin):
    """Transactional outbox; a new generation cannot be lost by an older worker."""

    __tablename__ = Tables.BackgroundJob
    __table_args__ = SqlAlchemyBase.extend_table_args(
        CheckConstraint("referenceId >= 1 AND generation >= 1 AND attempts >= 0", name="background_job_values_valid"),
        CheckConstraint("lastDurationMs IS NULL OR lastDurationMs >= 0", name="background_job_duration_valid"),
        CheckConstraint(
            "(state = 'leased' AND leaseToken IS NOT NULL AND leaseUntil IS NOT NULL AND claimedGeneration IS NOT NULL "
            "AND claimedGeneration >= 1) OR (state <> 'leased' AND leaseToken IS NULL AND leaseUntil IS NULL AND claimedGeneration IS NULL)",
            name="background_job_lease_valid",
        ),
        Index("ix_background_job_ready", "state", "runAfter", "leaseUntil"),
        Index("ix_background_job_reference", "referenceId", "kind", "state"),
    )

    kind: Mapped[JobKind] = mapped_column(SqlEnum(JobKind, native_enum=False, create_constraint=True, name="background_job_kind"), nullable=False)
    referenceId: Mapped[int] = mapped_column(Integer, nullable=False)
    dedupeKey: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    runAfter: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updatedAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    state: Mapped[JobState] = mapped_column(
        SqlEnum(JobState, native_enum=False, create_constraint=True, name="background_job_state"),
        nullable=False,
        default=JobState.ready,
        server_default="ready",
    )
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    leaseToken: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None)
    leaseUntil: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    claimedGeneration: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    lastErrorCode: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    lastStartedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    lastFinishedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    lastDurationMs: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=None)

    @staticmethod
    def enqueue(
        kind: JobKind, referenceId: int, *, now: datetime, run_after: datetime | None = None, preserve_retry: bool = False, db_sess: Session
    ) -> BackgroundJob:
        """Coalesce a signal; untrusted repeats cannot reset retries or revive failures."""
        if not isinstance(kind, JobKind) or type(referenceId) is not int or referenceId < 1 or type(preserve_retry) is not bool:
            raise ValueError("Invalid background job reference")
        now = as_utc_naive(now)
        scheduled = _schedule(as_utc_naive(run_after) if run_after is not None else now)
        key = f"{kind.value}:{referenceId}"
        values = dict(
            kind=kind,
            referenceId=referenceId,
            dedupeKey=key,
            runAfter=scheduled,
            createdAt=now.replace(microsecond=0),
            updatedAt=now.replace(microsecond=0),
        )
        updates = dict(
            runAfter=case(
                (BackgroundJob.state.in_((JobState.done, JobState.failed)), scheduled),
                (BackgroundJob.runAfter < scheduled, BackgroundJob.runAfter),
                else_=scheduled,
            ),
            generation=BackgroundJob.generation + 1,
            attempts=0,
            lastErrorCode=None,
            updatedAt=now.replace(microsecond=0),
            state=case((BackgroundJob.state == JobState.leased, JobState.leased), else_=JobState.ready),
        )
        if preserve_retry:
            failed = BackgroundJob.state == JobState.failed
            succeeded = and_(BackgroundJob.state == JobState.done, BackgroundJob.lastErrorCode.is_(None))
            updates = dict(
                runAfter=case(
                    (failed, BackgroundJob.runAfter),
                    (succeeded, scheduled),
                    (BackgroundJob.lastErrorCode.is_not(None), BackgroundJob.runAfter),
                    (BackgroundJob.runAfter < scheduled, BackgroundJob.runAfter),
                    else_=scheduled,
                ),
                generation=case((failed, BackgroundJob.generation), else_=BackgroundJob.generation + 1),
                attempts=case((succeeded, 0), else_=BackgroundJob.attempts),
                lastErrorCode=BackgroundJob.lastErrorCode,
                updatedAt=case((failed, BackgroundJob.updatedAt), else_=now.replace(microsecond=0)),
                state=case((failed, JobState.failed), (BackgroundJob.state == JobState.leased, JobState.leased), else_=JobState.ready),
            )
        dialect = db_sess.get_bind().dialect.name
        if dialect == "mysql":
            # MySQL evaluates assignments left to right: scheduling must see the old state.
            statement = mysql_insert(BackgroundJob).values(**values).on_duplicate_key_update(list(updates.items()))
        elif dialect == "sqlite":
            statement = sqlite_insert(BackgroundJob).values(**values).on_conflict_do_update(index_elements=["dedupeKey"], set_=updates)
        else:
            raise ValueError("Background jobs require MySQL or SQLite")
        db_sess.execute(statement)
        result = BackgroundJob.query(for_update=True, db_sess=db_sess).filter_by(dedupeKey=key).one()
        return result

    @staticmethod
    def claim(
        *,
        now: datetime | None = None,
        lease_seconds: int = 120,
        kinds: tuple[JobKind, ...] | None = None,
        db_sess: Session,
    ) -> JobLease | None:
        """Stage a short lease. Commit and close this transaction before running the job."""
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise ValueError("Invalid job lease duration")
        instant = _clock(now)
        eligible = or_(
            and_(BackgroundJob.state == JobState.ready, BackgroundJob.runAfter <= instant),
            and_(BackgroundJob.state == JobState.leased, BackgroundJob.leaseUntil <= instant),
        )
        candidates = select(BackgroundJob.id).where(eligible)
        if kinds is not None:
            candidates = candidates.where(BackgroundJob.kind.in_(kinds))
        # MySQL can lock every scanned row when a sorting FOR UPDATE query has
        # LIMIT 1. Find a bounded candidate batch without locks, then claim by PK
        # with a current eligibility check so another worker can claim its own row.
        identifiers = db_sess.execute(candidates.order_by(BackgroundJob.runAfter, BackgroundJob.id).limit(32)).scalars().all()
        job = None
        for identifier in identifiers:
            query = db_sess.query(BackgroundJob).filter(BackgroundJob.id == identifier, eligible)
            if kinds is not None:
                query = query.filter(BackgroundJob.kind.in_(kinds))
            job = query.with_for_update(skip_locked=True).populate_existing().first()
            if job is not None:
                instant = _clock(now)
                if (
                    job.state == JobState.ready
                    and job.runAfter <= instant
                    or job.state == JobState.leased
                    and job.leaseUntil is not None
                    and job.leaseUntil <= instant
                ):
                    break
                job = None
        if job is None:
            return None
        job.state = JobState.leased
        token, lease_until = str(uuid4()), (instant + timedelta(seconds=lease_seconds)).replace(microsecond=0)
        job.leaseToken = token
        job.leaseUntil = lease_until
        job.claimedGeneration = job.generation
        job.updatedAt = instant.replace(microsecond=0)
        job.lastStartedAt = instant.replace(microsecond=0)
        job.lastFinishedAt = None
        job.lastDurationMs = None
        job.attempts += 1
        db_sess.flush()
        return JobLease(job.id, job.kind, job.referenceId, token, job.generation, lease_until)

    @staticmethod
    def complete(lease: JobLease, *, now: datetime | None = None, duration_ms: int | None = None, db_sess: Session) -> bool:
        """A stale worker cannot acknowledge a new lease or a newer producer generation."""
        return BackgroundJob._finish(lease, now=now, retry_after=None, error_code=None, duration_ms=duration_ms, db_sess=db_sess)

    @staticmethod
    def retry(
        lease: JobLease,
        *,
        now: datetime | None = None,
        retry_after: int,
        error_code: str,
        preserve_delay: bool = False,
        duration_ms: int | None = None,
        db_sess: Session,
    ) -> bool:
        if type(retry_after) is not int or retry_after < 1 or re.fullmatch(r"[a-z0-9_]{1,64}", error_code) is None:
            raise ValueError("Invalid job retry metadata")
        return BackgroundJob._finish(
            lease,
            now=now,
            retry_after=retry_after,
            error_code=error_code,
            preserve_delay=preserve_delay,
            duration_ms=duration_ms,
            db_sess=db_sess,
        )

    @staticmethod
    def defer(
        lease: JobLease,
        *,
        retry_after: int,
        now: datetime | None = None,
        preserve_delay: bool = True,
        max_signal_delay: int | None = None,
        duration_ms: int | None = None,
        db_sess: Session,
    ) -> bool:
        """Schedule healthy polling/progress without counting it as a failed attempt."""
        if type(retry_after) is not int or retry_after < 1:
            raise ValueError("Invalid job polling interval")
        if max_signal_delay is not None and (type(max_signal_delay) is not int or max_signal_delay < 1):
            raise ValueError("Invalid job signal interval")
        return BackgroundJob._finish(
            lease,
            now=now,
            retry_after=retry_after,
            error_code=None,
            preserve_delay=preserve_delay,
            max_signal_delay=max_signal_delay,
            reset_attempts=True,
            duration_ms=duration_ms,
            db_sess=db_sess,
        )

    @staticmethod
    def fail(
        lease: JobLease,
        *,
        error_code: str,
        now: datetime | None = None,
        duration_ms: int | None = None,
        db_sess: Session,
    ) -> bool:
        """Keep an exhausted/permanent error visible; untrusted hints cannot revive it."""
        if re.fullmatch(r"[a-z0-9_]{1,64}", error_code) is None:
            raise ValueError("Invalid job error code")
        return BackgroundJob._finish(
            lease,
            now=now,
            retry_after=None,
            error_code=error_code,
            final_error=True,
            duration_ms=duration_ms,
            db_sess=db_sess,
        )

    @staticmethod
    def postpone_retry(
        lease: JobLease,
        *,
        retry_after: int,
        error_code: str,
        now: datetime | None = None,
        duration_ms: int | None = None,
        db_sess: Session,
    ) -> bool:
        """Keep failure history when a cooldown prevented another external attempt."""
        if type(retry_after) is not int or retry_after < 1 or re.fullmatch(r"[a-z0-9_]{1,64}", error_code) is None:
            raise ValueError("Invalid deferred retry metadata")
        return BackgroundJob._finish(
            lease,
            now=now,
            retry_after=retry_after,
            error_code=error_code,
            preserve_delay=True,
            refund_attempt=True,
            duration_ms=duration_ms,
            db_sess=db_sess,
        )

    @staticmethod
    def _finish(
        lease: JobLease,
        *,
        now: datetime | None,
        retry_after: int | None,
        error_code: str | None,
        preserve_delay: bool = False,
        max_signal_delay: int | None = None,
        reset_attempts: bool = False,
        final_error: bool = False,
        refund_attempt: bool = False,
        duration_ms: int | None = None,
        db_sess: Session,
    ) -> bool:
        if duration_ms is not None and (type(duration_ms) is not int or not 0 <= duration_ms < 2**63):
            raise ValueError("Invalid job execution duration")
        job = BackgroundJob.get(lease.job_id, for_update=True, db_sess=db_sess)
        instant = _clock(now)
        if (
            job is None
            or job.state != JobState.leased
            or job.leaseToken != lease.token
            or job.claimedGeneration != lease.generation
            or job.leaseUntil is None
            or job.leaseUntil <= instant
        ):
            return False
        changed = job.generation != lease.generation
        # A trusted new intent resets attempts to zero; preserve-retry hints don't.
        # Exhaustion may discard only the latter, never a new producer's work.
        if final_error and job.attempts > 0:
            changed = False
        job.state = JobState.ready if changed or retry_after is not None else JobState.failed if final_error else JobState.done
        if changed:
            if preserve_delay and retry_after is not None:
                if max_signal_delay is not None:
                    retry_after = min(retry_after, max_signal_delay)
                job.runAfter = max(job.runAfter, _schedule(instant + timedelta(seconds=retry_after)))
            else:
                job.runAfter = min(job.runAfter, _schedule(instant))
        elif retry_after is not None:
            job.runAfter = _schedule(instant + timedelta(seconds=retry_after))
        if reset_attempts:
            job.attempts = 0
        elif refund_attempt:
            job.attempts = max(0, job.attempts - 1)
        job.leaseToken = None
        job.leaseUntil = None
        job.claimedGeneration = None
        job.updatedAt = instant.replace(microsecond=0)
        job.lastFinishedAt = instant.replace(microsecond=0)
        job.lastDurationMs = duration_ms
        job.lastErrorCode = error_code
        db_sess.flush()
        return True
