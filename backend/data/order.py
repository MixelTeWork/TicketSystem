from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import (
    BINARY,
    BigInteger,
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
    orm,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from data._tables import Tables
from data.sales_states import DeliveryState, FulfillmentState, PaymentState, ReservationState

if TYPE_CHECKING:
    from data.order_item import OrderItem


class Order(SqlAlchemyBase, IdMixin):
    """A committed guest intent with immutable money/access and separate process states."""

    __tablename__ = Tables.Order
    __table_args__ = SqlAlchemyBase.extend_table_args(
        UniqueConstraint("saleId", "requestId", name="uq_order_sale_request"),
        CheckConstraint("total >= 1 AND total <= 92233720368547758", name="order_total_valid"),
        CheckConstraint("currency = 'RUB'", name="order_ruble_currency"),
        CheckConstraint("expiresAt > createdAt AND accessExpiresAt > createdAt", name="order_expiry_valid"),
        Index("ix_order_reservation_expiry", "reservationState", "expiresAt"),
    )
    __fields_hidden_in_log__: ClassVar[list[str]] = ["buyerEmail", "accessTokenHash", "requestHash"]
    IDENTITY_FIELDS: ClassVar[tuple[str, ...]] = (
        "saleId",
        "publicRef",
        "requestId",
        "requestHash",
        "accessTokenHash",
        "buyerEmail",
        "total",
        "currency",
        "createdAt",
        "expiresAt",
        "accessExpiresAt",
    )

    saleId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Sale}.id"), nullable=False)
    publicRef: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    requestId: Mapped[str] = mapped_column(String(36), nullable=False)
    requestHash: Mapped[str] = mapped_column(String(64), nullable=False)
    accessTokenHash: Mapped[bytes] = mapped_column(LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False)
    buyerEmail: Mapped[str] = mapped_column(String(254), nullable=False)
    total: Mapped[int] = mapped_column(BigInteger, nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expiresAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    accessExpiresAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="RUB", server_default="RUB")
    reservationState: Mapped[ReservationState] = mapped_column(
        Enum(ReservationState, native_enum=False, create_constraint=True, name="order_reservation_state"),
        nullable=False,
        default=ReservationState.held,
        server_default="held",
    )
    paymentState: Mapped[PaymentState] = mapped_column(
        Enum(PaymentState, native_enum=False, create_constraint=True, name="order_payment_state"),
        nullable=False,
        default=PaymentState.not_started,
        server_default="not_started",
    )
    fulfillmentState: Mapped[FulfillmentState] = mapped_column(
        Enum(FulfillmentState, native_enum=False, create_constraint=True, name="order_fulfillment_state"),
        nullable=False,
        default=FulfillmentState.pending,
        server_default="pending",
    )
    deliveryState: Mapped[DeliveryState] = mapped_column(
        Enum(DeliveryState, native_enum=False, create_constraint=True, name="order_delivery_state"),
        nullable=False,
        default=DeliveryState.pending,
        server_default="pending",
    )
    paidAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, active_history=True)
    issuedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, active_history=True)
    attentionCode: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)

    # Relationships use strings so discovery can import financial modules in any order.
    items: Mapped[list[OrderItem]] = orm.relationship("OrderItem", back_populates="order", init=False, default_factory=list)


@event.listens_for(Order, "before_update")
def _preserve_order_intent(mapper: Mapper[Order], connection: Connection, target: Order) -> None:
    state = inspect(target)
    if any(state.attrs[field].history.has_changes() for field in Order.IDENTITY_FIELDS):
        raise ValueError("The committed order intent is immutable")
    for field in ("paidAt", "issuedAt"):
        history = state.attrs[field].history
        if history.has_changes() and any(value is not None for value in history.deleted):
            raise ValueError(f"The confirmed {field} fact is immutable")


@event.listens_for(Order, "before_delete")
def _preserve_order_history(mapper: Mapper[Order], connection: Connection, target: Order) -> None:
    raise ValueError("Order history cannot be deleted through the ORM")
