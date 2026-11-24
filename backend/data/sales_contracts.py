from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, TypedDict
from uuid import UUID

from bafser import Constants, JsonObj, JsonParseError, PublicError

from data.promo_code import normalize_promo_code

_ITEM_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_HEX_SECRET = re.compile(r"[0-9a-f]{64}\Z")
_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}\Z")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _invalid_input() -> PublicError:
    # Parser exceptions may contain unknown attacker-controlled field names.
    return PublicError("Некорректные данные заказа", code="invalid_order_input")


def _text(value: str, maximum: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise _invalid_input()
    normalized = unicodedata.normalize("NFC", value.strip())
    if len(normalized) > maximum or required and not normalized or any(unicodedata.category(char).startswith("C") for char in normalized):
        raise _invalid_input()
    return normalized


def normalize_buyer_email(value: str) -> str:
    """Accept one ASCII local part and an IDNA DNS domain; SMTPUTF8 is not assumed."""
    address = _text(value, 254, required=True)
    if address.count("@") != 1:
        raise _invalid_input()
    local, domain = address.split("@")
    if _EMAIL_LOCAL.fullmatch(local) is None or local.startswith(".") or local.endswith(".") or ".." in local:
        raise _invalid_input()
    try:
        ascii_domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise _invalid_input() from None
    labels = ascii_domain.split(".")
    if len(labels) < 2 or any(_DOMAIN_LABEL.fullmatch(label) is None for label in labels):
        raise _invalid_input()
    normalized = f"{local}@{ascii_domain}"
    if len(normalized) > 254:
        raise _invalid_input()
    return normalized


@dataclass(frozen=True)
class CartItemInput:
    clientItemId: str
    typeId: int
    personName: str = field(repr=False)
    personLink: str = field(default="", repr=False)


@dataclass(frozen=True)
class CartInput:
    buyerEmail: str = field(repr=False)
    items: tuple[CartItemInput, ...]
    promoCode: str = field(default="", repr=False)


@dataclass(frozen=True)
class OrderIntent:
    cart: CartInput
    requestId: str
    accessToken: str = field(repr=False)
    quoteHash: str


def validate_cart(cart: CartInput, max_items: int | None = 20) -> CartInput:
    """Normalize domain inputs as well as HTTP DTOs without including submitted values in errors."""
    if not isinstance(cart, CartInput) or max_items is not None and (type(max_items) is not int or max_items < 1):
        raise _invalid_input()
    if not isinstance(cart.items, tuple) or not cart.items or max_items is not None and len(cart.items) > max_items:
        raise _invalid_input()
    items: list[CartItemInput] = []
    identities: set[str] = set()
    for item in cart.items:
        if not isinstance(item, CartItemInput) or not isinstance(item.clientItemId, str) or _ITEM_ID.fullmatch(item.clientItemId) is None:
            raise _invalid_input()
        if item.clientItemId in identities or type(item.typeId) is not int or not 1 <= item.typeId <= Constants.INT32_MAX:
            raise _invalid_input()
        identities.add(item.clientItemId)
        items.append(CartItemInput(item.clientItemId, item.typeId, _text(item.personName, 256, required=True), _text(item.personLink, 256)))
    promo = _text(cart.promoCode, 128)
    if promo:
        try:
            promo = normalize_promo_code(promo)[0]
        except PublicError:
            raise _invalid_input() from None
    return CartInput(normalize_buyer_email(cart.buyerEmail), tuple(items), promo)


def validate_intent(intent: OrderIntent, max_items: int | None = 20) -> OrderIntent:
    if not isinstance(intent, OrderIntent):
        raise _invalid_input()
    try:
        canonical = str(UUID(intent.requestId))
    except (ValueError, AttributeError, TypeError):
        raise _invalid_input() from None
    if (
        intent.requestId != canonical or not isinstance(intent.accessToken, str) or _HEX_SECRET.fullmatch(intent.accessToken) is None
        or not isinstance(intent.quoteHash, str) or _HEX_SECRET.fullmatch(intent.quoteHash) is None
    ):
        raise _invalid_input()
    return OrderIntent(validate_cart(intent.cart, max_items), canonical, intent.accessToken, intent.quoteHash)


class CartItemJson(JsonObj):
    clientItemId: str = JsonObj.field(min_length=1, max_length=64, pattern=r"[A-Za-z0-9_-]{1,64}")
    typeId: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)
    personName: str = JsonObj.field(min_length=1, max_length=512, repr=False)
    personLink: str = JsonObj.field(default="", max_length=512, repr=False)


class CartJson(JsonObj):
    buyerEmail: str = JsonObj.field(min_length=1, max_length=512, repr=False)
    cartItems: list[CartItemJson] = JsonObj.field(min_length=1)
    promoCode: str = JsonObj.field(default="", max_length=128, repr=False)

    def _parse(self, key: str, v: Any, json: dict[str, Any]):
        # `items` is JsonObj's own method; keep the HTTP name without shadowing it.
        if key == "items":
            return "cartItems"
        if key == "cartItems":
            raise JsonParseError("Unexpected field")
        return None

    def _serialize(self, key: str, v: Any):
        return ("items", v) if key == "cartItems" else None

    def to_input(self, max_items: int | None = 20) -> CartInput:
        return validate_cart(CartInput(
            self.buyerEmail,
            tuple(CartItemInput(item.clientItemId, item.typeId, item.personName, item.personLink) for item in self.cartItems),
            self.promoCode,
        ), max_items)


class OrderJson(CartJson):
    requestId: str = JsonObj.field(min_length=36, max_length=36)
    accessToken: str = JsonObj.field(min_length=64, max_length=64, repr=False)
    quoteHash: str = JsonObj.field(min_length=64, max_length=64)

    def to_intent(self, max_items: int | None = 20) -> OrderIntent:
        return validate_intent(OrderIntent(self.to_input(max_items), self.requestId, self.accessToken, self.quoteHash), max_items)


class QuotedItemData(TypedDict):
    clientItemId: str
    typeId: int
    basePrice: int
    discountAmount: int
    finalPrice: int
    promoApplied: bool


class QuoteData(TypedDict):
    items: list[QuotedItemData]
    total: int
    discountedCount: int
    quoteHash: str


class OrderStatusData(TypedDict):
    orderRef: str
    orderNumber: str
    expiresAt: str
    total: int
    currency: str
    reservationState: str
    paymentState: str
    fulfillmentState: str
    deliveryState: str
    attentionCode: str | None


class OrderData(QuoteData, OrderStatusData):
    pass
