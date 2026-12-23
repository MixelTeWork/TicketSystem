from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, ClassVar

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import (
    BINARY,
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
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

from data import Tables
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState

if TYPE_CHECKING:
    from data.ticket import Ticket
    from services.sales.contracts import OrderStatusData
    from services.sales.pricing import DiscountTerms, PricingResult


def format_order_number(order_id: int) -> str:
    return f"{order_id:08d}"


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

    def get_pricing(self) -> PricingResult:
        """Rebuild accepted terms; the command already holds Event/Sale/Order locks."""
        from services.sales.pricing import PricedItem, summarize_prices

        positions = OrderItem.query(for_update=True, db_sess=self.db_sess).filter_by(orderId=self.id).order_by(OrderItem.position).all()
        items = tuple(
            PricedItem(
                item.clientItemId,
                item.typeId,
                item.basePrice,
                item.discountAmount,
                item.finalPrice,
                item.get_discount_terms(),
            )
            for item in positions
        )
        result = summarize_prices(items)
        if result.total != self.total:
            raise ValueError("Order total does not match its immutable positions")
        return result

    def get_status_data(self) -> OrderStatusData:
        status: OrderStatusData = {
            "orderRef": self.publicRef,
            "orderNumber": format_order_number(self.id),
            "expiresAt": self.expiresAt.isoformat(timespec="seconds") + "Z",
            "accessExpiresAt": self.accessExpiresAt.isoformat(timespec="seconds") + "Z",
            "reservationState": self.reservationState.value,
            "paymentState": self.paymentState.value,
            "fulfillmentState": self.fulfillmentState.value,
            "deliveryState": self.deliveryState.value,
            "total": self.total,
            "currency": self.currency,
            "attentionCode": self.attentionCode,
        }
        if self.attentionCode == "payment_refunded" and self.fulfillmentState == FulfillmentState.issued:
            from data.sales.payment import PaymentAttempt

            payment = PaymentAttempt.query(db_sess=self.db_sess).filter_by(orderId=self.id).order_by(PaymentAttempt.number.desc()).first()
            if payment and payment.refundedAmountKopecks > 0 and not payment.disputed:
                status["refundState"] = "full" if payment.refundedAmountKopecks == self.total * 100 else "partial"
        return status


class OrderItem(SqlAlchemyBase, IdMixin):
    """One immutable bank basket position; visitor corrections live on the issued Ticket."""

    __tablename__ = Tables.OrderItem
    __table_args__ = SqlAlchemyBase.extend_table_args(
        UniqueConstraint("orderId", "position", name="uq_order_item_position"),
        UniqueConstraint("orderId", "clientItemId", name="uq_order_item_client"),
        CheckConstraint("position >= 1", name="order_item_position_positive"),
        CheckConstraint("basePrice >= 1 AND basePrice <= 2147483647 AND discountAmount >= 0 AND finalPrice >= 1", name="order_item_money_positive"),
        CheckConstraint("basePrice - discountAmount = finalPrice", name="order_item_money_matches"),
        CheckConstraint(
            "(discountAmount = 0 AND promoCodeId IS NULL AND promoCode IS NULL AND promoKind IS NULL "
            "AND promoValue IS NULL AND promoVersion IS NULL) OR "
            "(discountAmount > 0 AND promoCodeId IS NOT NULL AND promoCode IS NOT NULL "
            "AND promoKind IS NOT NULL AND promoValue IS NOT NULL AND promoVersion IS NOT NULL "
            "AND ((promoKind = 'percent' AND promoValue BETWEEN 1 AND 100) OR (promoKind = 'fixed' AND promoValue > 0)) "
            "AND promoVersion >= 1)",
            name="order_item_promo_snapshot",
        ),
        Index("ix_order_item_type", "typeId", "orderId"),
        Index("ix_order_item_promo", "promoCodeId", "orderId"),
    )

    orderId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Order}.id"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    clientItemId: Mapped[str] = mapped_column(String(64).with_variant(String(64, collation="utf8mb4_bin"), "mysql"), nullable=False)
    typeId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.TicketType}.id"), nullable=False)
    typeName: Mapped[str] = mapped_column(String(64), nullable=False)
    eventDate: Mapped[date] = mapped_column(Date, nullable=False)
    dayOffsets: Mapped[list[int]] = mapped_column(JSON, nullable=False)
    personName: Mapped[str] = mapped_column(String(256), nullable=False)
    personLink: Mapped[str] = mapped_column(String(256), nullable=False)
    basePrice: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discountAmount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    finalPrice: Mapped[int] = mapped_column(BigInteger, nullable=False)
    promoCodeId: Mapped[int | None] = mapped_column(Integer, ForeignKey(f"{Tables.PromoCode}.id"), nullable=True, default=None)
    promoCode: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    promoKind: Mapped[str | None] = mapped_column(String(8), nullable=True, default=None)
    promoValue: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    promoVersion: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)

    order: Mapped[Order] = orm.relationship("Order", back_populates="items", init=False)
    ticket: Mapped[Ticket | None] = orm.relationship("Ticket", back_populates="orderItem", uselist=False, init=False, default=None)

    def get_discount_terms(self) -> DiscountTerms | None:
        from services.sales.pricing import DiscountTerms

        if not self.discountAmount:
            return None
        if (
            self.promoCodeId is None
            or self.promoCode is None
            or self.promoKind not in ("percent", "fixed")
            or self.promoValue is None
            or self.promoVersion is None
        ):
            raise ValueError("Order position is missing its discount facts")
        return DiscountTerms(self.promoCodeId, self.promoCode, self.promoKind, self.promoValue, self.promoVersion)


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


@event.listens_for(OrderItem, "before_update")
def _preserve_order_position(mapper: Mapper[OrderItem], connection: Connection, target: OrderItem) -> None:
    from sqlalchemy import inspect

    if any(inspect(target).attrs[column.key].history.has_changes() for column in mapper.column_attrs):
        raise ValueError("Order positions are immutable; visitor corrections belong to Ticket")


@event.listens_for(OrderItem, "before_delete")
def _preserve_order_position_history(mapper: Mapper[OrderItem], connection: Connection, target: OrderItem) -> None:
    raise ValueError("Order positions are immutable; ticket deletion does not remove financial history")
