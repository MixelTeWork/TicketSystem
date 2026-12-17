from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from bafser import Constants


@dataclass(frozen=True)
class PriceInput:
    clientItemId: str
    typeId: int
    basePrice: int


@dataclass(frozen=True)
class DiscountTerms:
    promoId: int
    code: str
    kind: Literal["percent", "fixed"]
    value: int
    version: int


@dataclass(frozen=True)
class PricedItem:
    clientItemId: str
    typeId: int
    basePrice: int
    discountAmount: int
    finalPrice: int
    appliedPromo: DiscountTerms | None


@dataclass(frozen=True)
class PricingResult:
    items: tuple[PricedItem, ...]
    total: int
    discountedCount: int
    quoteHash: str

    @property
    def promo_limited(self) -> bool:
        """A partial discount can also result from rounding or the one-ruble minimum."""
        if not 0 < self.discountedCount < len(self.items):
            return False
        promo = next(item.appliedPromo for item in self.items if item.appliedPromo is not None)
        return any(item.appliedPromo is None and _discount_amount(item.basePrice, promo) > 0 for item in self.items)


def summarize_prices(items: tuple[PricedItem, ...]) -> PricingResult:
    """Summarize trusted priced positions, including immutable accepted order snapshots."""
    total = sum(item.finalPrice for item in items)
    discounted_count = sum(item.discountAmount > 0 for item in items)
    return PricingResult(items, total, discounted_count, _quote_hash(items, total, discounted_count))


def calculate_prices(
    items: Iterable[PriceInput],
    promo: DiscountTerms | None = None,
    available_uses: int = 0,
    *,
    max_items: int = 20,
) -> PricingResult:
    """Price server-owned inputs without reserving uses or consulting mutable state.

    Invalid inputs raise ValueError. Only positions with positive savings receive
    terms and consume a use; unused availability is excluded from the quote hash.
    """
    _require_integer("max_items", max_items, minimum=1)
    _require_integer("available_uses", available_uses, minimum=0)
    if promo is not None:
        _validate_promo(promo)
    snapshot = _validate_items(items, max_items)

    discounts = [0] * len(snapshot)
    if promo is not None and available_uses:
        potential = tuple(_discount_amount(item.basePrice, promo) for item in snapshot)
        eligible = (index for index, amount in enumerate(potential) if amount > 0)
        selected = sorted(eligible, key=lambda index: (-potential[index], index))[:available_uses]
        for index in selected:
            discounts[index] = potential[index]

    priced_items = tuple(
        PricedItem(
            clientItemId=item.clientItemId,
            typeId=item.typeId,
            basePrice=item.basePrice,
            discountAmount=discounts[index],
            finalPrice=item.basePrice - discounts[index],
            appliedPromo=promo if discounts[index] > 0 else None,
        )
        for index, item in enumerate(snapshot)
    )
    return summarize_prices(priced_items)


def _require_integer(name: str, value: int, *, minimum: int, maximum: int | None = None) -> None:
    if type(value) is not int or value < minimum or maximum is not None and value > maximum:
        bounds = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{name} must be an integer {bounds}")


def _validate_promo(promo: DiscountTerms) -> None:
    if not isinstance(promo, DiscountTerms):
        raise ValueError("promo must be DiscountTerms or None")
    _require_integer("promoId", promo.promoId, minimum=1, maximum=Constants.INT32_MAX)
    _require_integer("version", promo.version, minimum=1, maximum=Constants.INT32_MAX)
    if not isinstance(promo.code, str) or not promo.code.strip():
        raise ValueError("code must be a non-empty string")
    if promo.kind not in ("percent", "fixed"):
        raise ValueError("kind must be percent or fixed")
    _require_integer("value", promo.value, minimum=1, maximum=100 if promo.kind == "percent" else None)


def _validate_items(items: Iterable[PriceInput], max_items: int) -> tuple[PriceInput, ...]:
    try:
        snapshot = tuple(items)
    except TypeError as error:
        raise ValueError("items must be an iterable of PriceInput") from error
    if not 1 <= len(snapshot) <= max_items:
        raise ValueError(f"items must contain 1..{max_items} positions")

    client_ids: set[str] = set()
    for item in snapshot:
        if not isinstance(item, PriceInput):
            raise ValueError("items must contain only PriceInput")
        if not isinstance(item.clientItemId, str) or not item.clientItemId.strip():
            raise ValueError("clientItemId must be a non-empty string")
        if item.clientItemId in client_ids:
            raise ValueError("clientItemId must be unique within the cart")
        client_ids.add(item.clientItemId)
        _require_integer("typeId", item.typeId, minimum=1, maximum=Constants.INT32_MAX)
        _require_integer("basePrice", item.basePrice, minimum=1, maximum=Constants.INT32_MAX)
    return snapshot


def _discount_amount(base_price: int, promo: DiscountTerms) -> int:
    amount = (base_price * promo.value + 50) // 100 if promo.kind == "percent" else promo.value
    return min(base_price - 1, amount)


def _promo_snapshot(promo: DiscountTerms | None) -> dict[str, str | int] | None:
    if promo is None:
        return None
    return {"promoId": promo.promoId, "code": promo.code, "kind": promo.kind, "value": promo.value, "version": promo.version}


def _quote_hash(items: tuple[PricedItem, ...], total: int, discounted_count: int) -> str:
    facts = {
        "items": [
            {
                "clientItemId": item.clientItemId,
                "typeId": item.typeId,
                "basePrice": item.basePrice,
                "discountAmount": item.discountAmount,
                "finalPrice": item.finalPrice,
                "appliedPromo": _promo_snapshot(item.appliedPromo),
            }
            for item in items
        ],
        "total": total,
        "discountedCount": discounted_count,
    }
    canonical = json.dumps(facts, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
