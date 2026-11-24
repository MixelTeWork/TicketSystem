from __future__ import annotations

from datetime import datetime

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import BINARY, CheckConstraint, DateTime, Integer, LargeBinary, case
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from data._tables import Tables
from utils.dates import as_utc_naive


class RateLimitBucket(SqlAlchemyBase, IdMixin):
    """A bounded-lived HMAC key and saturated counter; no raw IP/email is stored."""

    __tablename__ = Tables.RateLimitBucket
    __table_args__ = SqlAlchemyBase.extend_table_args(CheckConstraint("count >= 1", name="rate_bucket_count_positive"))

    bucketKey: Mapped[bytes] = mapped_column(LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False, unique=True)
    expiresAt: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    @staticmethod
    def increment(bucket_key: bytes, maximum: int, *, expires_at: datetime, db_sess: Session) -> int:
        """Atomically count one request; caller commits its separate rate transaction."""
        if len(bucket_key) != 32 or type(maximum) is not int or not 1 <= maximum < 2**31 - 1:
            raise ValueError("Invalid rate bucket")
        values = dict(bucketKey=bucket_key, expiresAt=as_utc_naive(expires_at), count=1)
        updates = {"count": case((RateLimitBucket.count < maximum + 1, RateLimitBucket.count + 1), else_=maximum + 1)}
        dialect = db_sess.get_bind().dialect.name
        if dialect == "mysql":
            statement = mysql_insert(RateLimitBucket).values(**values).on_duplicate_key_update(**updates)
        elif dialect == "sqlite":
            statement = sqlite_insert(RateLimitBucket).values(**values).on_conflict_do_update(index_elements=["bucketKey"], set_=updates)
        else:
            raise ValueError("Rate buckets require MySQL or SQLite")
        db_sess.execute(statement)
        return RateLimitBucket.query(for_update=True, db_sess=db_sess).filter_by(bucketKey=bucket_key).one().count
