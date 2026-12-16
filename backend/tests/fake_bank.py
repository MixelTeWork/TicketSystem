"""Deterministic test bank; importing it never enables a production gateway."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import re
from threading import Lock
from uuid import NAMESPACE_URL, uuid5

from services.sales.gateway import (
    GatewayError, GatewayErrorCode, GatewayState, PaymentLookup, PaymentObservation,
    Registration, RegistrationIntent, valid_bank_id, validate_registration_intent,
)


class FakeGateway:
    testing_only = True

    def __init__(self, *, fingerprint: str = "f" * 64) -> None:
        if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("Invalid fake profile fingerprint")
        self.fingerprint = fingerprint
        self.registration_enabled = True
        self.register_calls: list[RegistrationIntent] = []
        self.status_calls: list[PaymentLookup] = []
        self.before_register: Callable[[RegistrationIntent], None] | None = None
        self.before_status: Callable[[PaymentLookup], None] | None = None
        self.register_error_before_store: GatewayErrorCode | None = None
        self.register_error_after_store: GatewayErrorCode | None = None
        self.status_error: GatewayErrorCode | None = None
        self._lock = Lock()
        self._registrations: dict[str, Registration] = {}
        self._observations: dict[str, PaymentObservation] = {}
        self._bank_to_merchant: dict[str, str] = {}

    def validate_registration(self, intent: RegistrationIntent) -> None:
        validate_registration_intent(intent)
        if not self.registration_enabled:
            raise GatewayError("bank_profile_not_ready")

    @staticmethod
    def payment_url(bank_order_id: str) -> str:
        return f"https://bank.example.test/pay?mdOrder={bank_order_id}"

    def can_resume_payment(self, order_status: int | None, action_code: int | None, payment_state: str | None) -> bool:
        return order_status == 0 and action_code in (0, -100) and payment_state == "CREATED"

    def validate_payment_url(self, url: str, bank_order_id: str) -> bool:
        return valid_bank_id(bank_order_id) and url == self.payment_url(bank_order_id)

    def register(self, intent: RegistrationIntent) -> Registration:
        self.validate_registration(intent)
        with self._lock:
            self.register_calls.append(intent)
        if self.before_register is not None:
            self.before_register(intent)
        with self._lock:
            if self.register_error_before_store is not None:
                raise GatewayError(self.register_error_before_store)
            registration = self._registrations.get(intent.merchant_order_id)
            if registration is None:
                bank_id = str(uuid5(NAMESPACE_URL, "ticketsystem-fake-bank:" + intent.merchant_order_id))
                registration = Registration(intent.merchant_order_id, bank_id, self.payment_url(bank_id))
                self._registrations[intent.merchant_order_id] = registration
                self._bank_to_merchant[bank_id] = intent.merchant_order_id
                self._observations[intent.merchant_order_id] = PaymentObservation(
                    intent.merchant_order_id, bank_id, intent.amount_kopecks, intent.currency,
                    0, 0, GatewayState.pending,
                )
            if self.register_error_after_store is not None:
                raise GatewayError(self.register_error_after_store)
            return registration

    def status(self, lookup: PaymentLookup) -> PaymentObservation:
        with self._lock:
            self.status_calls.append(lookup)
        if self.before_status is not None:
            self.before_status(lookup)
        with self._lock:
            if self.status_error is not None:
                raise GatewayError(self.status_error)
            merchant_id = self._bank_to_merchant.get(lookup.bank_order_id) if lookup.bank_order_id is not None else lookup.merchant_order_id
            if merchant_id is None or merchant_id not in self._observations:
                raise GatewayError("bank_order_not_found")
            # Return the stored bank facts, never values copied from the lookup.
            return self._observations[merchant_id]

    def observation(self, merchant_order_id: str) -> PaymentObservation:
        with self._lock:
            return self._observations[merchant_order_id]

    def set_observation(self, merchant_order_id: str, observation: PaymentObservation) -> None:
        """Allow deliberate inconsistent/stale responses in command boundary tests."""
        with self._lock:
            if merchant_order_id not in self._observations:
                raise ValueError("Fake order has not been registered")
            self._observations[merchant_order_id] = observation

    def pay(self, merchant_order_id: str, *, refunded_kopecks: int = 0) -> None:
        with self._lock:
            previous = self._observations[merchant_order_id]
            self._observations[merchant_order_id] = replace(
                previous, paid_amount_kopecks=previous.amount_kopecks,
                refunded_amount_kopecks=refunded_kopecks, state=GatewayState.paid,
            )

    def close(self, merchant_order_id: str) -> None:
        with self._lock:
            previous = self._observations[merchant_order_id]
            if previous.paid_amount_kopecks or previous.refunded_amount_kopecks:
                raise ValueError("A paid fake order cannot become an unpaid closure")
            self._observations[merchant_order_id] = replace(previous, state=GatewayState.closed)
