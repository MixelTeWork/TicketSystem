from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import ClassVar

from bafser import IdMixin, SqlAlchemyBase
from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, event, inspect
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.engine import Connection
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from data._tables import Tables


class DeliveryPartState(str, Enum):
    ready = "ready"
    sending = "sending"
    sent = "sent"
    failed = "failed"
    skipped = "skipped"
    superseded = "superseded"


class DeliveryPart(SqlAlchemyBase, IdMixin):
    """An immutable mail plan and its fenced SMTP result; never a new ticket issue."""

    __tablename__ = Tables.DeliveryPart
    __table_args__ = SqlAlchemyBase.extend_table_args(
        UniqueConstraint("orderId", "batchNumber", "partNumber", name="uq_delivery_part_number"),
        CheckConstraint("batchNumber >= 1 AND partNumber >= 1 AND partNumber <= partCount AND attempts >= 0", name="delivery_part_values_valid"),
        CheckConstraint("source IN ('initial', 'repack', 'resend')", name="delivery_part_source_valid"),
        CheckConstraint(
            "(state = 'sending' AND leaseToken IS NOT NULL AND leaseUntil IS NOT NULL) OR "
            "(state <> 'sending' AND leaseToken IS NULL AND leaseUntil IS NULL)",
            name="delivery_part_lease_valid",
        ),
        CheckConstraint(
            "(state = 'sent' AND sentAt IS NOT NULL AND sentTicketIds IS NOT NULL) OR (state <> 'sent' AND sentAt IS NULL AND sentTicketIds IS NULL)",
            name="delivery_part_sent_valid",
        ),
        CheckConstraint(
            "(state IN ('sent', 'skipped', 'superseded') AND completedAt IS NOT NULL) OR "
            "(state NOT IN ('sent', 'skipped', 'superseded') AND completedAt IS NULL)",
            name="delivery_part_completion_valid",
        ),
        Index("ix_delivery_part_ready", "orderId", "state", "runAfter"),
    )
    IDENTITY_FIELDS: ClassVar[tuple[str, ...]] = (
        "orderId",
        "batchNumber",
        "partNumber",
        "partCount",
        "ticketIds",
        "messageId",
        "source",
        "createdAt",
    )
    __fields_hidden_in_log__: ClassVar[list[str]] = ["leaseToken"]

    orderId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Order}.id"), nullable=False)
    batchNumber: Mapped[int] = mapped_column(Integer, nullable=False)
    partNumber: Mapped[int] = mapped_column(Integer, nullable=False)
    partCount: Mapped[int] = mapped_column(Integer, nullable=False)
    ticketIds: Mapped[list[int]] = mapped_column(MutableList.as_mutable(JSON), nullable=False, active_history=True)
    messageId: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updatedAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    runAfter: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    state: Mapped[DeliveryPartState] = mapped_column(
        SqlEnum(DeliveryPartState, native_enum=False, create_constraint=True, name="delivery_part_state"),
        nullable=False,
        default=DeliveryPartState.ready,
        server_default="ready",
        active_history=True,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    leaseToken: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None)
    leaseUntil: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    sentAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None, active_history=True)
    sentTicketIds: Mapped[list[int] | None] = mapped_column(
        MutableList.as_mutable(JSON(none_as_null=True)),
        nullable=True,
        default=None,
        active_history=True,
    )
    completedAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    lastErrorCode: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


@event.listens_for(DeliveryPart, "before_insert")
def _validate_delivery_plan(mapper: Mapper[DeliveryPart], connection: Connection, target: DeliveryPart) -> None:
    if (
        not isinstance(target.ticketIds, list)
        or not target.ticketIds
        or any(type(identifier) is not int or identifier < 1 for identifier in target.ticketIds)
        or len(set(target.ticketIds)) != len(target.ticketIds)
    ):
        raise ValueError("A delivery plan must contain unique positive ticket IDs")


@event.listens_for(DeliveryPart, "before_update")
def _preserve_delivery_history(mapper: Mapper[DeliveryPart], connection: Connection, target: DeliveryPart) -> None:
    state = inspect(target)
    if any(state.attrs[field].history.has_changes() for field in DeliveryPart.IDENTITY_FIELDS):
        raise ValueError("The mail part plan is immutable")
    previous_state = state.attrs.state.load_history()
    previous_states = (*previous_state.deleted, *previous_state.unchanged)
    terminal = (DeliveryPartState.sent, DeliveryPartState.skipped, DeliveryPartState.superseded)
    if any(value in terminal for value in previous_states) and any(attribute.history.has_changes() for attribute in state.attrs):
        raise ValueError("The completed mail part history is immutable")


@event.listens_for(DeliveryPart, "before_delete")
def _preserve_delivery_record(mapper: Mapper[DeliveryPart], connection: Connection, target: DeliveryPart) -> None:
    raise ValueError("Mail delivery history cannot be deleted through the ORM")
