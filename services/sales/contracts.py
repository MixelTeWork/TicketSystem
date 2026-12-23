from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import TypedDict
from uuid import UUID

from bafser import Constants, JsonObj, JsonParseError, PublicError
from typing_extensions import NotRequired

from data.sales.promo import normalize_promo_code

_HEX_SECRET = re.compile(r"[0-9a-f]{64}\Z")
_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}\Z")
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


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


class CartItemJson(JsonObj, frozen=True):
    clientItemId: str = JsonObj.field(min_length=1, max_length=64, pattern=r"[A-Za-z0-9_-]{1,64}")
    typeId: int = JsonObj.field(min_value=1, max_value=Constants.INT32_MAX)
    personName: str = JsonObj.field(min_length=1, max_length=256, repr=False)
    personLink: str = JsonObj.field(default="", max_length=256, repr=False)

    def _normalize(self) -> None:
        try:
            object.__setattr__(self, "personName", _text(self.personName, 256, required=True))
            object.__setattr__(self, "personLink", _text(self.personLink, 256))
        except PublicError:
            raise JsonParseError("Некорректные данные посетителя") from None


class CartJson(JsonObj, frozen=True):
    buyerEmail: str = JsonObj.field(min_length=1, max_length=254, repr=False)
    items: list[CartItemJson] = JsonObj.field(min_length=1)
    promoCode: str = JsonObj.field(default="", max_length=128, repr=False)

    def _normalize(self) -> None:
        try:
            object.__setattr__(self, "buyerEmail", normalize_buyer_email(self.buyerEmail))
            promo = _text(self.promoCode, 128)
            object.__setattr__(self, "promoCode", normalize_promo_code(promo)[0] if promo else "")
        except PublicError:
            raise JsonParseError("Некорректные данные заказа") from None

    def _validate_object(self) -> str | None:
        identifiers = [item.clientItemId for item in self.items]
        if len(identifiers) != len(set(identifiers)):
            return "Идентификаторы посетителей не должны повторяться"
        return None


class OrderJson(CartJson, frozen=True):
    requestId: str = JsonObj.field(min_length=36, max_length=36)
    accessToken: str = JsonObj.field(min_length=64, max_length=64, repr=False)
    quoteHash: str = JsonObj.field(min_length=64, max_length=64)

    def to_intent(self, max_items: int | None = 20) -> OrderIntent:
        return validate_intent(OrderIntent(self, self.requestId, self.accessToken, self.quoteHash), max_items)


@dataclass(frozen=True)
class OrderIntent:
    cart: CartJson
    requestId: str
    accessToken: str = field(repr=False)
    quoteHash: str


def validate_cart(cart: CartJson, max_items: int | None = 20) -> CartJson:
    """Validate the canonical immutable input for both HTTP and direct commands."""
    if not isinstance(cart, CartJson) or max_items is not None and (type(max_items) is not int or max_items < 1):
        raise _invalid_input()
    if JsonObj.validate(cart) is not None or max_items is not None and len(cart.items) > max_items:
        raise _invalid_input()
    return cart


def validate_intent(intent: OrderIntent, max_items: int | None = 20) -> OrderIntent:
    if not isinstance(intent, OrderIntent):
        raise _invalid_input()
    validate_cart(intent.cart, max_items)
    try:
        canonical = str(UUID(intent.requestId))
    except (ValueError, AttributeError, TypeError):
        raise _invalid_input() from None
    if (
        intent.requestId != canonical
        or not isinstance(intent.accessToken, str)
        or _HEX_SECRET.fullmatch(intent.accessToken) is None
        or not isinstance(intent.quoteHash, str)
        or _HEX_SECRET.fullmatch(intent.quoteHash) is None
    ):
        raise _invalid_input()
    return intent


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
    promoLimited: bool
    quoteHash: str


class PurchasedTicketData(TypedDict):
    file: str
    position: int
    personName: str
    typeName: str


class PurchasedTicketsData(TypedDict):
    expiresAt: str
    total: int
    tickets: list[PurchasedTicketData]


class OrderStatusData(TypedDict):
    ticketFiles: NotRequired[PurchasedTicketsData]
    refundState: NotRequired[str]
    orderRef: str
    orderNumber: str
    expiresAt: str
    accessExpiresAt: str
    retryAttempt: NotRequired[int]
    total: int
    currency: str
    reservationState: str
    paymentState: str
    fulfillmentState: str
    deliveryState: str
    attentionCode: str | None


class OrderData(QuoteData, OrderStatusData):
    pass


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
