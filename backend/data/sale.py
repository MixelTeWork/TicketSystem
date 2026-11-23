from __future__ import annotations

from datetime import datetime
from typing import ClassVar
from uuid import uuid4

from bafser import IdMixin, Log, PublicError, SqlAlchemyBase, get_datetime_utc
from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, event, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, mapped_column

from data._roles import Roles
from data._tables import Tables
from data.event import Event
from data.user import User
from utils.dates import as_utc_naive


class Sale(SqlAlchemyBase, IdMixin):
    """One event's developer-configured sale; credentials belong to deployment config."""

    __tablename__ = Tables.Sale
    __table_args__ = SqlAlchemyBase.extend_table_args(
        CheckConstraint("catalogVersion >= 1", name="sale_catalog_version_positive"),
        CheckConstraint("publishedVersion >= 0 AND publishedVersion <= catalogVersion", name="sale_published_version_valid"),
    )
    IDENTITY_FIELDS: ClassVar[tuple[str, ...]] = ("eventId", "sellerId", "publicKey", "createdAt")

    eventId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Event}.id"), unique=True, nullable=False)
    sellerId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.User}.id"), nullable=False)
    publicKey: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    catalogVersion: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    publishedVersion: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")

    @staticmethod
    def configure(actor: User, event: Event, seller: User) -> Sale:
        """Stage a closed sale under Event lock; the caller owns commit/rollback."""
        event.require_for_update()
        session = event.db_sess
        if actor.get_session() is not session or seller.get_session() is not session:
            raise ValueError("Sale participants must belong to the Event session")
        if actor.deleted or not actor.is_admin():
            raise PublicError("Настройка продажи доступна администратору", status=403)
        if event.deleted or seller.deleted or not seller.has_any_role((Roles.owner,)):
            raise PublicError("Для продажи нужен действующий продавец с ролью Владыка")
        existing = Sale.query(for_update=True, db_sess=session).filter_by(eventId=event.id).first()
        if existing is not None:
            if existing.sellerId != seller.id:
                raise PublicError("Продавец уже настроенной продажи не меняется", status=409)
            return existing
        sale = Sale(eventId=event.id, sellerId=seller.id, publicKey=uuid4().hex, createdAt=as_utc_naive(get_datetime_utc()))
        session.add(sale)
        Log.added(sale, actor, commit=False, db_sess=session)
        return sale


@event.listens_for(Sale, "before_update")
def _preserve_sale_identity(mapper: Mapper[Sale], connection: Connection, target: Sale) -> None:
    if any(inspect(target).attrs[field].history.has_changes() for field in Sale.IDENTITY_FIELDS):
        raise ValueError("Sale identity is immutable; disable sales instead")
