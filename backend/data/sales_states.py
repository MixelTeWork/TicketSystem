"""Independent payment, reservation, fulfillment and delivery state dimensions."""

from enum import Enum


class ReservationState(str, Enum):
    held = "held"
    consumed = "consumed"
    released = "released"


class PaymentState(str, Enum):
    not_started = "not_started"
    registering = "registering"
    pending = "pending"
    unknown = "unknown"
    paid = "paid"
    closed = "closed"
    manual_review = "manual_review"


class FulfillmentState(str, Enum):
    pending = "pending"
    issued = "issued"
    manual_review = "manual_review"


class DeliveryState(str, Enum):
    pending = "pending"
    partial = "partial"
    sent = "sent"
    failed = "failed"
