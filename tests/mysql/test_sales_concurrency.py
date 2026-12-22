from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from factories import single_day_variant

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

    from data.user import User
    from fixture_types import UserFactory

pytestmark = pytest.mark.mysql
NOW = datetime(2026, 11, 19, 12)


@pytest.fixture(autouse=True)
def require_mysql(app: Flask):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production-compatible MySQL current reads and locking")


@pytest.fixture
def sale_catalog(db_session: Session, admin: User, user_factory: UserFactory) -> tuple[int, int, int, int]:
    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale

    owner = user_factory("financial-owner", "Seller", Roles.owner)
    event = Event.new(admin, "Concurrent sales", date(2026, 12, 1))
    Event.get(event.id, for_update=True, db_sess=db_session)
    variant = single_day_variant(admin, event, "Admission", 100, NOW)
    sale = Sale.configure(admin, event, owner)
    promo = PromoCode.add(admin, event, "INITIAL", "percent", 20, 10, NOW + timedelta(days=7))
    db_session.commit()
    return event.id, variant.id, sale.id, promo.id


def test_promo_usage_ignores_old_repeatable_read_snapshot(sale_catalog: tuple[int, int, int, int]):
    from bafser import PublicError, db_session

    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.payment import PaymentAttempt
    from data.sales.promo import PromoCode
    from data.sales.states import PaymentState
    from data.user import User

    event_id, type_id, sale_id, promo_id = sale_catalog
    with db_session.create_session() as reader:
        reader.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        assert reader.connection().get_isolation_level() == "REPEATABLE READ"
        assert PromoCode.get(promo_id, db_sess=reader) is not None
        assert reader.query(OrderItem).count() == 0
        with db_session.create_session() as writer:
            Event.get(event_id, for_update=True, db_sess=writer)
            order = Order(
                saleId=sale_id, publicRef=str(uuid4()), requestId=str(uuid4()), requestHash="1" * 64,
                accessTokenHash=b"2" * 32, buyerEmail="buyer@example.test", total=80,
                createdAt=NOW - timedelta(hours=1), expiresAt=NOW - timedelta(minutes=40),
                accessExpiresAt=NOW + timedelta(days=1), paymentState=PaymentState.unknown,
            )
            writer.add(order)
            writer.flush()
            writer.add(OrderItem(
                orderId=order.id, position=1, clientItemId="held", typeId=type_id, typeName="Admission",
                eventDate=date(2026, 12, 1), dayOffsets=[0], personName="Visitor", personLink="",
                basePrice=100, discountAmount=20, finalPrice=80, promoCodeId=promo_id, promoCode="INITIAL",
                promoKind="percent", promoValue=20, promoVersion=1,
            ))
            writer.add(PaymentAttempt(
                orderId=order.id, number=1, merchantOrderId=uuid4().hex, expectedAmountKopecks=8000,
                startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
                createdAt=NOW - timedelta(hours=1), state=PaymentState.unknown,
            ))
            writer.commit()
        # A plain count still sees the old snapshot. Capacity decisions must not.
        assert reader.query(OrderItem).count() == 0
        event = Event.get(event_id, for_update=True, db_sess=reader)
        promo = PromoCode.get(promo_id, for_update=True, db_sess=reader)
        actor = User.get_admin(db_sess=reader)
        assert event is not None and promo is not None and actor is not None
        assert promo.usage(event) == {"paid": 0, "held": 1, "remaining": 9}
        with pytest.raises(PublicError) as error:
            promo.update(actor, event, "INITIAL", "percent", 20, 0, NOW + timedelta(days=7), True, expected_version=promo.version)
        assert error.value.code == "promo_limit_in_use"
        reader.rollback()


def test_concurrent_equivalent_promo_codes_have_one_permanent_claim(
    db_session: Session, sale_catalog: tuple[int, int, int, int]
):
    from bafser import PublicError, db_session as session_factory

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias, normalize_promo_code
    from data.user import User

    event_id, _, _, _ = sale_catalog
    start = threading.Barrier(2)

    def create(code: str) -> str:
        with session_factory.create_session() as session:
            actor = User.get_admin(db_sess=session)
            assert actor is not None
            start.wait(timeout=10)
            event = Event.get(event_id, for_update=True, db_sess=session)
            assert event is not None
            try:
                PromoCode.add(actor, event, code, "fixed", 10, 100, NOW + timedelta(days=7))
                session.commit()
                return "created"
            except PublicError as error:
                session.rollback()
                return error.code or "unexpected_error"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, ("Ё-PROMO", "е\u0308-promo"), timeout=30))
    assert sorted(results) == ["created", "promo_code_exists"]
    db_session.rollback()
    digest = normalize_promo_code("ё-promo")[2]
    assert PromoCode.query(db_sess=db_session).filter_by(eventId=event_id, codeHash=digest).count() == 1
    assert PromoCodeAlias.query(db_sess=db_session).filter_by(eventId=event_id, codeHash=digest).count() == 1


def test_usage_requires_refresh_of_stale_promo_limit(sale_catalog: tuple[int, int, int, int]):
    from bafser import ForUpdateRequiredError, db_session

    from data.event import Event
    from data.sales.promo import PromoCode
    from data.user import User

    event_id, _, _, promo_id = sale_catalog
    with db_session.create_session() as reader:
        reader.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        cached = PromoCode.get(promo_id, db_sess=reader)
        assert cached is not None and cached.maxUses == 10
        with db_session.create_session() as writer:
            event = Event.get(event_id, for_update=True, db_sess=writer)
            promo = PromoCode.get(promo_id, for_update=True, db_sess=writer)
            actor = User.get_admin(db_sess=writer)
            assert event is not None and promo is not None and actor is not None
            promo.update(actor, event, "INITIAL", "percent", 20, 1, NOW + timedelta(days=7), True, expected_version=promo.version)
            writer.commit()
        event = Event.get(event_id, for_update=True, db_sess=reader)
        assert event is not None and cached.maxUses == 10
        with pytest.raises(ForUpdateRequiredError):
            cached.usage(event)
        refreshed = PromoCode.get(promo_id, for_update=True, db_sess=reader)
        assert refreshed is cached and cached.maxUses == 1
        assert refreshed.usage(event) == {"paid": 0, "held": 0, "remaining": 1}
