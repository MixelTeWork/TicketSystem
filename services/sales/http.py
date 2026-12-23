"""Guest checkout input and independent rate counters before financial locks."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from datetime import datetime, timezone
from typing import TypeVar

from bafser import JsonObj, PublicError, RateLimitError, db_session, get_datetime_utc, get_json
from flask import Response, current_app, request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

from data.rate_limit import RateLimitBucket
from utils.dates import as_utc_naive

_Input = TypeVar("_Input", bound=JsonObj)


def log_sales_rejection(response: Response) -> Response:
    """Keep the API error code without logging the buyer's request or response body."""
    if response.status_code >= 400:
        data = response.get_json(silent=True) if response.is_json else None
        code = data.get("code") if isinstance(data, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            code = "http_error"
        level = logging.WARNING if response.status_code >= 500 else logging.INFO
        logging.log(level, "sales_rejected endpoint=%s status=%s code=%s", request.endpoint, response.status_code, code)
    return response


class SalesRateLimitError(RateLimitError):
    def __init__(self, retry_after: int):
        super().__init__(retry_after, "Слишком много запросов. Повторите позже.")


def check_sales_rate_limit(scope: str, maximum: int, *, now: datetime | None = None) -> None:
    """Count in a separate committed transaction before any Event/Order lock is taken."""
    if scope not in ("quotes", "orders", "status", "payments", "payment_checks", "payment_notifications"):
        raise ValueError("Unknown sales rate scope")
    _check_rate(scope, request.remote_addr or "unknown", maximum, window_seconds=60, now=now)


def check_order_payment_status_rate(order_id: int, *, now: datetime | None = None) -> None:
    # A return from the bank must not consume the buyer's explicit resume/retry allowance.
    _check_rate("order_payment_check", str(order_id), 2, window_seconds=5, now=now)


def check_order_payment_lookup_rate(order_id: int, *, now: datetime | None = None, retry: bool = False) -> None:
    """Limit explicit bank lookups shared by all browser tabs of an authorized order."""
    _check_rate("order_payment_retry" if retry else "order_payment_lookup", str(order_id), 1, window_seconds=5, now=now)


def _check_rate(scope: str, subject: str, maximum: int, *, window_seconds: int, now: datetime | None) -> None:
    secret = current_app.config["RATE_LIMIT_SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    if not isinstance(secret, bytes) or not secret:
        raise ValueError("RATE_LIMIT_SECRET_KEY must be a nonempty secret")
    instant = as_utc_naive(now if now is not None else get_datetime_utc())
    # A naive datetime is stored UTC, never the host's local timezone.
    seconds = int(instant.replace(tzinfo=timezone.utc).timestamp())
    window = seconds // window_seconds
    identity = f"v1\0{scope}\0{window}\0{subject}".encode("utf-8")
    key = hmac.new(secret, identity, hashlib.sha256).digest()
    expires = datetime.fromtimestamp((window + 2) * window_seconds, timezone.utc).replace(tzinfo=None)
    with db_session.create_session() as session:
        count = RateLimitBucket.increment(key, maximum, expires_at=expires, db_sess=session)
        session.commit()
    if count > maximum:
        raise SalesRateLimitError(window_seconds - seconds % window_seconds)


def parse_sales_json(schema: type[_Input]) -> _Input:
    """Use existing DTO validation without echoing submitted keys or private values."""
    if not request.is_json:
        raise UnsupportedMediaType()
    try:
        body, is_json = get_json(request)
        if not is_json or not isinstance(body, dict):
            raise ValueError("JSON object required")
        value = schema.new(body)
        if JsonObj.validate(value) is not None:
            raise ValueError("Invalid sales DTO")
        return value
    except (BadRequest, ValueError, TypeError):
        raise PublicError("Некорректные данные заказа", code="invalid_order_input") from None


def get_order_bearer() -> str:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer ") or len(authorization) != 71:
        raise PublicError("Заказ не найден", code="order_not_found", status=404)
    return authorization[7:]
