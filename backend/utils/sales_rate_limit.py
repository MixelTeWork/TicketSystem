from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone

from bafser import PublicError, db_session, get_datetime_utc
from flask import current_app, request

from data.rate_limit_bucket import RateLimitBucket
from utils.dates import as_utc_naive


class SalesRateLimitError(PublicError):
    status = 429
    code = "rate_limit_exceeded"

    def __init__(self, retry_after: int):
        super().__init__("Слишком много запросов. Повторите позже.")
        self.retry_after = retry_after


def check_sales_rate_limit(scope: str, maximum: int, *, now: datetime | None = None) -> None:
    """Count in a separate committed transaction before any Event/Order lock is taken."""
    if scope not in ("quotes", "orders", "status", "payments", "payment_notifications"):
        raise ValueError("Unknown sales rate scope")
    secret = current_app.config["SALES_SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    if not isinstance(secret, bytes) or not secret:
        raise ValueError("SALES_SECRET_KEY must be a nonempty secret")
    instant = as_utc_naive(now if now is not None else get_datetime_utc())
    # A naive datetime is stored UTC, never the host's local timezone.
    seconds = int(instant.replace(tzinfo=timezone.utc).timestamp())
    window = seconds // 60
    identity = f"v1\0{scope}\0{window}\0{request.remote_addr or 'unknown'}".encode("utf-8")
    key = hmac.new(secret, identity, hashlib.sha256).digest()
    expires = datetime.fromtimestamp((window + 2) * 60, timezone.utc).replace(tzinfo=None)
    with db_session.create_session() as session:
        count = RateLimitBucket.increment(key, maximum, expires_at=expires, db_sess=session)
        session.commit()
    if count > maximum:
        raise SalesRateLimitError(60 - seconds % 60)
