from __future__ import annotations

import hashlib
import hmac
import re
from typing import TYPE_CHECKING

from bafser import PublicError

if TYPE_CHECKING:
    from data.sales.order import Order


def hash_order_access_token(token: str) -> bytes:
    if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise PublicError("Заказ или продажа не найдены", status=404, code="sales_not_found")
    return hashlib.sha256(bytes.fromhex(token)).digest()


def matches_order_token(order: Order, token_hash: bytes) -> bool:
    """Compare only the secret; commands retain their expiry checks and errors."""
    return hmac.compare_digest(order.accessTokenHash, token_hash)
