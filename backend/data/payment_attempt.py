from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import (
    BINARY,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    event,
    inspect,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from data._tables import Tables
from data.payment_gateway import PAYMENT_URL_MAX_LENGTH
from data.sales_states import PaymentState


class PaymentAttempt(SqlAlchemyBase, IdMixin):
    """Durable intent before HTTPS; unknown outcomes retain the unique active slot."""

    __tablename__ = Tables.PaymentAttempt
    __table_args__ = SqlAlchemyBase.extend_table_args(
        UniqueConstraint("orderId", "number", name="uq_payment_attempt_number"),
        UniqueConstraint("orderId", "activeSlot", name="uq_payment_attempt_active"),
        UniqueConstraint("orderId", "startRequestId", name="uq_payment_attempt_request"),
        CheckConstraint(
            "(startRequestId IS NULL AND gatewayFingerprint IS NULL AND dispatchedAt IS NULL) OR "
            "(startRequestId IS NOT NULL AND gatewayFingerprint IS NOT NULL)",
            name="payment_attempt_intent_metadata",
        ),
        CheckConstraint("number >= 1", name="payment_attempt_number_positive"),
        CheckConstraint("activeSlot IS NULL OR activeSlot = 1", name="payment_attempt_slot_valid"),
        CheckConstraint(
            "(state IN ('registering', 'pending', 'unknown', 'manual_review') AND activeSlot IS NOT NULL AND activeSlot = 1) "
            "OR (state IN ('paid', 'closed') AND activeSlot IS NULL)",
            name="payment_attempt_active_state",
        ),
        CheckConstraint("expectedAmountKopecks >= 100 AND expectedAmountKopecks % 100 = 0", name="payment_attempt_amount_positive"),
        CheckConstraint(
            "paidAmountKopecks >= 0 AND refundedAmountKopecks >= 0 AND refundedAmountKopecks <= paidAmountKopecks",
            name="payment_attempt_facts_valid",
        ),
        CheckConstraint("state <> 'not_started'", name="payment_attempt_started"),
        CheckConstraint("currency = 'RUB'", name="payment_attempt_currency"),
        Index("ix_payment_attempt_reconcile", "state", "checkedAt"),
    )
    __fields_hidden_in_log__: ClassVar[list[str]] = ["paymentUrl", "gatewayFingerprint"]
    IDENTITY_FIELDS: ClassVar[tuple[str, ...]] = (
        "orderId",
        "number",
        "merchantOrderId",
        "expectedAmountKopecks",
        "currency",
        "createdAt",
        "startRequestId",
        "gatewayFingerprint",
    )

    orderId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Order}.id"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    merchantOrderId: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expectedAmountKopecks: Mapped[int] = mapped_column(BigInteger, nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="RUB", server_default="RUB")
    state: Mapped[PaymentState] = mapped_column(
        Enum(PaymentState, native_enum=False, create_constraint=True, name="payment_attempt_state"),
        nullable=False,
        default=PaymentState.registering,
        server_default="registering",
    )
    # Explicit None represents a terminal attempt; SQLAlchemy must not replace it
    # with the default active slot during INSERT.
    activeSlot: Mapped[int | None] = mapped_column(Integer().evaluates_none(), nullable=True, default=1)
    bankOrderId: Mapped[str | None] = mapped_column(
        String(128).with_variant(String(128, collation="utf8mb4_bin"), "mysql"),
        nullable=True,
        unique=True,
        default=None,
        active_history=True,
    )
    paymentUrl: Mapped[str | None] = mapped_column(String(PAYMENT_URL_MAX_LENGTH), nullable=True, default=None)
    paidAmountKopecks: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    refundedAmountKopecks: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    checkedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    errorCode: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    startRequestId: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None, active_history=True)
    gatewayFingerprint: Mapped[bytes | None] = mapped_column(
        LargeBinary(32).with_variant(BINARY(32), "mysql"),
        nullable=True,
        default=None,
        active_history=True,
    )
    dispatchedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, active_history=True)
    observationState: Mapped[str | None] = mapped_column(String(16), nullable=True, default=None)
    observationReason: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    observationVersion: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    disputed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    providerOrderStatus: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    providerActionCode: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    providerPaymentState: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)


@event.listens_for(PaymentAttempt, "before_update")
def _preserve_payment_identity(mapper: Mapper[PaymentAttempt], connection: Connection, target: PaymentAttempt) -> None:
    state = inspect(target)
    if any(state.attrs[field].history.has_changes() for field in PaymentAttempt.IDENTITY_FIELDS):
        raise ValueError("The registered payment intent is immutable")
    history = state.attrs.bankOrderId.history
    if history.has_changes() and any(value is not None for value in history.deleted):
        raise ValueError("The bank order identity cannot be replaced")
    dispatched = state.attrs.dispatchedAt.history
    if dispatched.has_changes() and any(value is not None for value in dispatched.deleted):
        raise ValueError("The payment dispatch fact cannot be replaced")


@event.listens_for(PaymentAttempt, "before_delete")
def _preserve_payment_history(mapper: Mapper[PaymentAttempt], connection: Connection, target: PaymentAttempt) -> None:
    raise ValueError("Payment history cannot be deleted through the ORM")
