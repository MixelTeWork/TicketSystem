"""Small normalized boundary between financial commands and the single bank client."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Literal, Protocol

PAYMENT_URL_MAX_LENGTH = 2048


class GatewayState(str, Enum):
    pending = "pending"
    declined = "declined"
    paid = "paid"
    closed = "closed"
    unknown = "unknown"


class ObservationReason(str, Enum):
    disputed = "disputed"
    authorization_reversed = "authorization_reversed"
    partial_payment = "partial_payment"
    unsupported_status = "unsupported_status"
    inconsistent_status = "inconsistent_status"


GatewayErrorCode = Literal[
    "bank_profile_not_ready",
    "bank_invalid_request",
    "bank_unavailable",
    "bank_invalid_response",
    "bank_order_not_found",
]


class GatewayError(Exception):
    """A safe fixed code, never a raw provider response or credential-bearing cause."""

    def __init__(self, code: GatewayErrorCode, *, detail: str = "") -> None:
        self.code = code
        # Internal diagnostics only. Never include request bodies or arbitrary provider strings.
        self.detail = detail
        super().__init__(code)


@dataclass(frozen=True)
class BasketItem:
    position_id: str
    item_code: str
    name: str = field(repr=False)
    amount_kopecks: int


@dataclass(frozen=True)
class RegistrationIntent:
    merchant_order_id: str
    amount_kopecks: int
    currency: str
    created_at: datetime
    expires_at: datetime
    buyer_email: str = field(repr=False)
    items: tuple[BasketItem, ...] = field(repr=False)
    order_ref: str


@dataclass(frozen=True)
class Registration:
    merchant_order_id: str
    bank_order_id: str
    payment_url: str = field(repr=False)


@dataclass(frozen=True)
class PaymentLookup:
    merchant_order_id: str
    bank_order_id: str | None
    amount_kopecks: int
    currency: str


@dataclass(frozen=True)
class PaymentObservation:
    merchant_order_id: str
    bank_order_id: str
    amount_kopecks: int
    currency: str
    paid_amount_kopecks: int
    refunded_amount_kopecks: int
    state: GatewayState
    uncertainty_reason: ObservationReason | None = None
    disputed: bool = False
    provider_order_status: int | None = None
    provider_action_code: int | None = None
    provider_payment_state: str | None = None


class PaymentGateway(Protocol):
    @property
    def fingerprint(self) -> str:
        """SHA256 hex of the semantic merchant profile; password rotation is excluded."""
        ...

    @property
    def testing_only(self) -> bool: ...

    def validate_registration(self, intent: RegistrationIntent) -> None:
        """Pure validation before committing any dispatch; must perform no IO."""
        ...

    def register(self, intent: RegistrationIntent) -> Registration: ...

    def status(self, lookup: PaymentLookup) -> PaymentObservation:
        """Declined ends this registration. Closed also ends the payment window for this order."""
        ...

    def can_resume_payment(self, order_status: int | None, action_code: int | None, payment_state: str | None) -> bool:
        """Whether the last verified provider status permits reopening the same form."""
        ...

    def validate_payment_url(self, url: str, bank_order_id: str) -> bool:
        """Pure trusted-origin/operation binding check before returning a bank link."""
        ...


def valid_bank_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def valid_merchant_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def valid_amount(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 2**63 - 1


def validate_registration_intent(intent: RegistrationIntent) -> None:
    """Validate the application-owned request; wire-specific limits belong to AlfaConfig."""
    if (
        not isinstance(intent, RegistrationIntent)
        or not valid_merchant_id(intent.merchant_order_id)
        or not valid_amount(intent.amount_kopecks, minimum=100)
        or intent.currency != "RUB"
        or not isinstance(intent.created_at, datetime)
        or not isinstance(intent.expires_at, datetime)
        or intent.created_at.tzinfo is not None
        or intent.expires_at.tzinfo is not None
        or intent.expires_at <= intent.created_at
        or not isinstance(intent.buyer_email, str)
        or not 1 <= len(intent.buyer_email) <= 254
        or any(ord(char) < 32 or ord(char) == 127 for char in intent.buyer_email)
        or not isinstance(intent.items, tuple)
        or not intent.items
    ):
        raise GatewayError("bank_invalid_request")
    positions: set[str] = set()
    codes: set[str] = set()
    total = 0
    for item in intent.items:
        if (
            not isinstance(item, BasketItem)
            or not isinstance(item.position_id, str)
            or re.fullmatch(r"[1-9][0-9]{0,11}", item.position_id) is None
            or item.position_id in positions
            or not isinstance(item.item_code, str)
            or re.fullmatch(r"[1-9][0-9]{0,19}", item.item_code) is None
            or item.item_code in codes
            or not isinstance(item.name, str)
            or not 1 <= len(item.name) <= 100
            or any(ord(char) < 32 or ord(char) == 127 for char in item.name)
            or not valid_amount(item.amount_kopecks, minimum=100)
        ):
            raise GatewayError("bank_invalid_request")
        positions.add(item.position_id)
        codes.add(item.item_code)
        total += item.amount_kopecks
    if total != intent.amount_kopecks:
        raise GatewayError("bank_invalid_request")
