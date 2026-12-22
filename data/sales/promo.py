from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from typing import ClassVar, Literal, TypedDict, cast

from bafser import Constants, IdMixin, Log, PublicError, SqlAlchemyBase, get_datetime_utc, get_db_session
from sqlalchemy import (
    BINARY,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
    event,
    or_,
    select,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapped, Mapper, Session, mapped_column

from data import Roles, Tables
from data.event import Event
from data.user import User
from utils.dates import as_moscow, as_utc_naive

PromoKind = Literal["percent", "fixed"]
_CODE_PATTERN = re.compile(r"[A-Za-zА-Яа-яЁё0-9_-]{1,64}\Z")
# fmt: off
_VISUAL_CHARACTERS = str.maketrans({
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "0", "Р": "P",
    "С": "C", "Т": "T", "У": "Y", "Х": "X", "З": "3", "O": "0",
})
# fmt: on


class PromoUsage(TypedDict):
    paid: int
    held: int
    remaining: int


class PromoCodeData(TypedDict):
    id: int
    eventId: int
    code: str
    kind: PromoKind
    value: int
    maxUses: int
    expiresAt: str | None
    enabled: bool
    version: int
    usage: PromoUsage


def normalize_promo_code(value: str) -> tuple[str, str, bytes]:
    """Trim/NFC/casefold, retaining Ё and the distinction between Latin/Cyrillic."""
    if not isinstance(value, str):
        raise PublicError("Промокод должен быть строкой")
    display = unicodedata.normalize("NFC", value.strip())
    if _CODE_PATTERN.fullmatch(display) is None:
        raise PublicError("Промокод: до 64 русских/латинских букв, цифр, дефисов или подчёркиваний")
    normalized = display.casefold()
    return display, normalized, hashlib.sha256(normalized.encode("utf-8")).digest()


def promo_visual_hash(normalized_code: str) -> bytes:
    """Compare a bounded set of visual lookalikes, without accepting them during checkout."""
    visual = normalized_code.upper().translate(_VISUAL_CHARACTERS)
    return hashlib.sha256(visual.encode("utf-8")).digest()


class PromoCode(SqlAlchemyBase, IdMixin):
    """Editable future discount terms; immutable order items account for real uses."""

    __tablename__ = Tables.PromoCode
    __table_args__ = SqlAlchemyBase.extend_table_args(
        CheckConstraint("maxUses >= 0 AND version >= 1", name="promo_limits_valid"),
        CheckConstraint(
            "(kind = 'percent' AND value BETWEEN 1 AND 100) OR (kind = 'fixed' AND value BETWEEN 1 AND 2147483647)",
            name="promo_discount_valid",
        ),
    )
    __fields_hidden_in_log__: ClassVar[list[str]] = ["codeHash"]

    eventId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Event}.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    normalizedCode: Mapped[str] = mapped_column(String(64), nullable=False)
    codeHash: Mapped[bytes] = mapped_column(LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    maxUses: Mapped[int] = mapped_column(Integer, nullable=False)
    expiresAt: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    createdAt: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="1")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    @staticmethod
    def _validate_terms(kind: str, value: int, maxUses: int) -> None:
        if kind not in ("percent", "fixed") or type(value) is not int or not 1 <= value <= Constants.INT32_MAX:
            raise PublicError("Некорректная скидка промокода")
        if kind == "percent" and value > 100:
            raise PublicError("Процент скидки должен быть от 1 до 100")
        if type(maxUses) is not int or not 0 <= maxUses <= Constants.INT32_MAX:
            raise PublicError("Некорректный лимит использований промокода")

    @staticmethod
    def _normalize_expiry(value: datetime | None) -> datetime | None:
        """Keep deadlines portable to SQL and the Moscow editor; naive inputs are UTC."""
        if value is None:
            return None
        message = "Срок действия промокода должен быть между 1000 и 9999 годами по UTC и МСК"
        try:
            expiry = as_utc_naive(value)
            as_moscow(expiry)
        except (OverflowError, ValueError):
            raise PublicError(message, status=400) from None
        if expiry.year < 1000:
            raise PublicError(message, status=400)
        # Floor fractions before persistence so DATETIME(0) cannot extend the deadline.
        return expiry.replace(microsecond=0)

    @staticmethod
    def _check_actor(actor: User, event: Event) -> Session:
        event.require_for_update()
        if actor.get_session() is not event.get_session():
            raise ValueError("Promo actor must belong to the Event session")
        if actor.deleted or not (actor.is_admin() or actor.has_any_role((Roles.manager,))) or not actor.has_access(event.id):
            raise PublicError("Нет доступа к промокодам мероприятия", status=403)
        if event.deleted:
            raise PublicError("Мероприятие удалено", status=409)
        return event.db_sess

    @staticmethod
    def all_for_event(actor: User, event: Event) -> list[PromoCode]:
        """Load all settings, including expired/disabled codes, for current usage reads."""
        session = PromoCode._check_actor(actor, event)
        return PromoCode.query(for_update=True, db_sess=session).filter_by(eventId=event.id).order_by(PromoCode.id).all()

    def get_dict(self, usage: PromoUsage | None = None) -> PromoCodeData:
        """Expose editable terms and counts without historical aliases or binary hashes."""
        if usage is None:
            raise ValueError("Current promo usage is required for serialization")
        return {
            "id": self.id,
            "eventId": self.eventId,
            "code": self.code,
            "kind": cast(PromoKind, self.kind),
            "value": self.value,
            "maxUses": self.maxUses,
            "expiresAt": as_utc_naive(self.expiresAt).replace(tzinfo=timezone.utc).isoformat() if self.expiresAt is not None else None,
            "enabled": self.enabled,
            "version": self.version,
            "usage": usage,
        }

    @staticmethod
    def add(actor: User, event: Event, code: str, kind: PromoKind, value: int, maxUses: int, expiresAt: datetime | None) -> PromoCode:
        """Stage settings and their permanent name claim under the caller's Event lock."""
        session = PromoCode._check_actor(actor, event)
        PromoCode._validate_terms(kind, value, maxUses)
        expiry = PromoCode._normalize_expiry(expiresAt)
        display, normalized, digest = normalize_promo_code(code)
        promo = PromoCode(
            eventId=event.id,
            code=display,
            normalizedCode=normalized,
            codeHash=digest,
            kind=kind,
            value=value,
            maxUses=maxUses,
            expiresAt=expiry,
            createdAt=as_utc_naive(get_datetime_utc()),
        )
        session.add(promo)
        Log.added(promo, actor, commit=False, db_sess=session)
        PromoCodeAlias.claim(session, event.id, promo.id, normalized, digest)
        return promo

    @staticmethod
    def find_current(eventId: int, code: str, *, for_update: bool = False, db_sess: Session | None = None) -> PromoCode | None:
        """Resolve only the current code; historical aliases merely retain their name claim."""
        session = db_sess if db_sess is not None else get_db_session()
        _, _, digest = normalize_promo_code(code)
        return PromoCodeAlias.resolve_current(session, eventId, digest, for_update=for_update)

    def unused_counts(self) -> PromoUsage:
        return {"paid": 0, "held": 0, "remaining": self.maxUses}

    def usage(self, event: Event) -> PromoUsage:
        return PromoCode.usage_for_event(event, [self])[self.id]

    @staticmethod
    def usage_for_event(event: Event, promos: list[PromoCode]) -> dict[int, PromoUsage]:
        """One current read under the Event and Promo locks, even with an older MySQL snapshot."""
        from data.sales.order import Order, OrderItem
        from data.sales.sale import Sale
        from data.sales.states import ReservationState

        event.require_for_update()
        session = event.db_sess
        usage: dict[int, PromoUsage] = {}
        for promo in promos:
            if promo.eventId != event.id or promo.get_session() is not session:
                raise ValueError("Promo belongs to another Event/session")
            promo.require_for_update()
            usage[promo.id] = promo.unused_counts()
        if not usage:
            return usage

        rows = session.execute(
            select(OrderItem.promoCodeId, Order.paidAt)
            .join(Order, Order.id == OrderItem.orderId)
            .join(Sale, Sale.id == Order.saleId)
            .where(
                Sale.eventId == event.id,
                OrderItem.promoCodeId.in_(list(usage)),
                OrderItem.discountAmount > 0,
                or_(Order.paidAt.is_not(None), Order.reservationState == ReservationState.held),
            )
            .order_by(Order.id, OrderItem.id)
            .with_for_update(read=True)
        )
        for promo_id, paid_at in rows:
            counts = usage[promo_id]
            if paid_at is None:
                counts["held"] += 1
            else:
                counts["paid"] += 1
            counts["remaining"] = max(0, counts["remaining"] - 1)
        return usage

    def update(
        self,
        actor: User,
        event: Event,
        code: str,
        kind: PromoKind,
        value: int,
        maxUses: int,
        expiresAt: datetime | None,
        enabled: bool,
        *,
        expected_version: int,
    ) -> PromoUsage:
        session = PromoCode._check_actor(actor, event)
        self.require_for_update()
        if self.eventId != event.id or self.get_session() is not session:
            raise ValueError("Promo belongs to another Event/session")
        self._validate_terms(kind, value, maxUses)
        expiry = self._normalize_expiry(expiresAt)

        display, normalized, digest = normalize_promo_code(code)
        new_values = (display, normalized, digest, kind, value, maxUses, expiry, enabled)
        if new_values == (self.code, self.normalizedCode, self.codeHash, self.kind, self.value, self.maxUses, self.expiresAt, self.enabled):
            return self.usage(event)
        if self.version != expected_version:
            raise PublicError("Промокод уже изменён. Обновите условия перед сохранением.", code="promo_outdated", status=409)

        usage = self.usage(event)
        remaining = maxUses - usage["paid"] - usage["held"]
        if remaining < 0:
            raise PublicError("Лимит меньше оплаченных и удерживаемых использований", code="promo_limit_in_use", status=409)
        PromoCodeAlias.claim(session, event.id, self.id, normalized, digest)

        self.code = display
        self.normalizedCode = normalized
        self.codeHash = digest
        self.kind = kind
        self.value = value
        self.maxUses = maxUses
        self.expiresAt = expiry
        self.enabled = enabled
        self.version += 1

        Log.updated(self, actor, commit=False, db_sess=session)
        usage["remaining"] = remaining
        return usage


class PromoCodeAlias(SqlAlchemyBase, IdMixin):
    """An exact binary, permanent name claim; old aliases cannot create new discounts."""

    __tablename__ = Tables.PromoCodeAlias
    __table_args__ = SqlAlchemyBase.extend_table_args(
        UniqueConstraint("eventId", "codeHash", name="uq_promo_alias_event_hash"),
        Index("ix_promo_alias_visual", "eventId", "visualHash"),
    )
    __fields_hidden_in_log__: ClassVar[list[str]] = ["codeHash", "visualHash"]

    eventId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.Event}.id"), nullable=False)
    promoCodeId: Mapped[int] = mapped_column(Integer, ForeignKey(f"{Tables.PromoCode}.id"), nullable=False)
    normalizedCode: Mapped[str] = mapped_column(String(64), nullable=False)
    codeHash: Mapped[bytes] = mapped_column(LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False)
    visualHash: Mapped[bytes] = mapped_column(LargeBinary(32).with_variant(BINARY(32), "mysql"), nullable=False)

    @staticmethod
    def find(session: Session, eventId: int, digest: bytes, *, for_update: bool = False) -> PromoCodeAlias | None:
        return PromoCodeAlias.query(for_update=for_update, db_sess=session).filter_by(eventId=eventId, codeHash=digest).first()

    @staticmethod
    def claim(session: Session, eventId: int, promoCodeId: int, normalizedCode: str, digest: bytes) -> None:
        """Permanently claim a name, or accept a claim owned by the same promo."""
        claimed_event = Event.get(eventId, includeDeleted=True, db_sess=session)
        if claimed_event is None:
            raise ValueError("Promo claims require an existing Event")
        claimed_event.require_for_update()
        visual_hash = promo_visual_hash(normalizedCode)
        # Every writer already holds Event, so aliases with the same visual
        # claim can only belong to this promo. Multiple aliases of one promo
        # remain useful after a rename and must not prevent that rename.
        conflicting = session.execute(
            select(PromoCodeAlias.id)
            .where(
                PromoCodeAlias.eventId == eventId,
                PromoCodeAlias.visualHash == visual_hash,
                PromoCodeAlias.promoCodeId != promoCodeId,
            )
            .limit(1)
            .with_for_update()
        ).first()
        if conflicting is not None:
            raise PublicError("Похожий промокод уже использовался в мероприятии", code="promo_code_exists", status=409)
        existing = PromoCodeAlias.find(session, eventId, digest, for_update=True)
        if existing is not None:
            if existing.promoCodeId != promoCodeId:
                raise PublicError("Такой промокод уже использовался в мероприятии", code="promo_code_exists", status=409)
            return
        session.add(
            PromoCodeAlias(
                eventId=eventId,
                promoCodeId=promoCodeId,
                normalizedCode=normalizedCode,
                codeHash=digest,
                visualHash=visual_hash,
            )
        )

    @staticmethod
    def resolve_current(session: Session, eventId: int, digest: bytes, *, for_update: bool = False) -> PromoCode | None:
        """Resolve current names only, keeping historical names inactive."""
        alias = PromoCodeAlias.find(session, eventId, digest, for_update=for_update)
        if alias is None:
            return None

        promo = PromoCode.get(alias.promoCodeId, for_update=for_update, db_sess=session)
        if promo is None or promo.eventId != eventId or promo.codeHash != digest:
            return None

        return promo


@event.listens_for(PromoCodeAlias, "before_update")
@event.listens_for(PromoCodeAlias, "before_delete")
def _preserve_promo_alias(mapper: Mapper[PromoCodeAlias], connection: Connection, target: PromoCodeAlias) -> None:
    raise ValueError("Historical promo code claims are immutable")
