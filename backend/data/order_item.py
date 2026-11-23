from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import JSON, BigInteger, CheckConstraint, Date, ForeignKey, Index, Integer, String, UniqueConstraint, event, orm
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from data._tables import Tables

if TYPE_CHECKING:
    from data.order import Order
    from data.ticket import Ticket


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


@event.listens_for(OrderItem, "before_update")
def _preserve_order_position(mapper: Mapper[OrderItem], connection: Connection, target: OrderItem) -> None:
    from sqlalchemy import inspect

    if any(inspect(target).attrs[column.key].history.has_changes() for column in mapper.column_attrs):
        raise ValueError("Order positions are immutable; visitor corrections belong to Ticket")


@event.listens_for(OrderItem, "before_delete")
def _preserve_order_position_history(mapper: Mapper[OrderItem], connection: Connection, target: OrderItem) -> None:
    raise ValueError("Order positions are immutable; ticket deletion does not remove financial history")
