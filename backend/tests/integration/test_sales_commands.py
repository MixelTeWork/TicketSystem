from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from bafser import Log, PublicError
from factories import single_day_variant
import pytest
from sqlalchemy.exc import DBAPIError, OperationalError

from services.sales.orders import expire_order, get_order_status, quote_cart, reserve_order
from services.sales.config import SalesConfig
from services.sales.contracts import CartJson, OrderIntent
from sales_inputs import make_cart, make_visitor

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from data.user import User
    from fixture_types import UserFactory


NOW = datetime(2026, 11, 19, 12)


@dataclass(frozen=True)
class SalesContext:
    event_id: int
    sale_id: int
    sale_key: str
    type_ids: tuple[int, int, int]
    promo_id: int
    config: SalesConfig


@pytest.fixture
def sales_context(db_session: Session, admin: User, user_factory: UserFactory, tmp_path: Path) -> SalesContext:
    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale
    from data.ticket_category import TicketCategory
    from data.ticket_type import TicketType

    seller = user_factory("command-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Guest sales", date(2026, 12, 1), twoDays=True)
    Event.get(event.id, for_update=True, db_sess=db_session)
    sale = Sale.configure(admin, event, seller)
    first = single_day_variant(admin, event, "Standard", 100, NOW, quantity=20)
    second = single_day_variant(admin, event, "Premium", 300, NOW, quantity=20)
    category = TicketCategory.add(admin, event, "Both days", NOW)
    third = TicketType.add(admin, event, "Weekend", 500, NOW, category=category, dayOffsets=[0, 1], quantity=None)
    for variant in (first, second, third):
        variant.onlineSaleEnabled = True
    sale.enabled = True
    promo = PromoCode.add(admin, event, "ДРУГ-20", "percent", 20, 2, NOW + timedelta(days=1))
    context = SalesContext(
        event.id, sale.id, sale.publicKey, (first.id, second.id, third.id), promo.id,
        SalesConfig(enabled=True, seller_id=seller.id, public_origin="https://example.test",
                    catalog_dir=tmp_path / "public", private_dir=tmp_path / "private"),
    )
    db_session.commit()
    return context


def _cart(context: SalesContext, *, type_ids: tuple[int, ...] | None = None, promo: str = "") -> CartJson:
    return make_cart(
        "buyer@example.test",
        tuple(make_visitor(f"visitor-{index}", type_id, f"Visitor {index}", f"https://example.test/{index}")
              for index, type_id in enumerate(type_ids or (context.type_ids[0],))),
        promo,
    )


def _intent(context: SalesContext, cart: CartJson) -> OrderIntent:
    quote = quote_cart(context.sale_key, cart, config=context.config, now=NOW)
    return OrderIntent(cart, str(uuid4()), "a" * 64, quote["quoteHash"])


def test_manager_seller_does_not_need_the_system_owner_role(db_session, sales_context):
    from bafser import UserRole

    from data import Roles
    from data.sales.sale import Sale

    seller_id = Sale.get(sales_context.sale_id, db_sess=db_session).sellerId
    db_session.query(UserRole).filter_by(userId=seller_id, roleId=Roles.owner).delete()
    db_session.add(UserRole(userId=seller_id, roleId=Roles.manager))
    db_session.commit()
    assert quote_cart(sales_context.sale_key, _cart(sales_context), config=sales_context.config, now=NOW)["total"] == 100
    db_session.query(UserRole).filter_by(userId=seller_id, roleId=Roles.manager).delete()
    db_session.commit()
    with pytest.raises(PublicError) as rejected:
        quote_cart(sales_context.sale_key, _cart(sales_context), config=sales_context.config, now=NOW)
    assert rejected.value.code == "sales_closed"


def test_reserve_mixed_cart_persists_one_complete_intent_and_recovery_jobs(db_session: Session, sales_context: SalesContext):
    from data.sales.jobs import BackgroundJob, JobKind
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    context = sales_context
    intent = _intent(context, _cart(context, type_ids=context.type_ids, promo="друг-20"))
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert result["total"] == 740
    assert result["discountedCount"] == 2
    assert [item["discountAmount"] for item in result["items"]] == [0, 60, 100]
    assert result["expiresAt"] == "2026-11-19T12:20:00Z"
    assert result["reservationState"] == "held" and result["paymentState"] == "not_started"
    db_session.expire_all()
    order = Order.query(db_sess=db_session).one()
    assert order.accessTokenHash == hashlib.sha256(bytes.fromhex(intent.accessToken)).digest()
    assert order.buyerEmail == "buyer@example.test" and order.total == 740
    positions = OrderItem.query(db_sess=db_session).order_by(OrderItem.position).all()
    assert [item.position for item in positions] == [1, 2, 3]
    assert [item.personName for item in positions] == ["Visitor 0", "Visitor 1", "Visitor 2"]
    assert [item.dayOffsets for item in positions] == [[0], [0], [0, 1]]
    assert [item.promoCode for item in positions] == [None, "ДРУГ-20", "ДРУГ-20"]
    assert Ticket.query(db_sess=db_session).count() == 0
    expiry = BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.expire_order, referenceId=order.id).one()
    assert expiry.runAfter == NOW + timedelta(minutes=20)
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.publish_catalog, referenceId=context.sale_id).count() == 1


def test_expiry_audits_transition_once_without_duplicate_order_history(db_session: Session, sales_context: SalesContext):
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context, promo="ДРУГ-20"))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert reserve_order(context.sale_key, intent, config=context.config, now=NOW) == accepted
    order = Order.query(db_sess=db_session).one()
    order_id, token_hash = order.id, order.accessTokenHash.hex()

    def audit():
        db_session.rollback()
        return Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order_id).order_by(Log.id).all()

    assert audit() == []
    assert expire_order(order_id, now=NOW + timedelta(minutes=19)) is False
    assert expire_order(order_id, now=NOW + timedelta(minutes=20)) is True
    assert expire_order(order_id, now=NOW + timedelta(minutes=21)) is False
    logs = audit()
    assert [row.actionCode for row in logs] == ["updated"]
    assert [row.date for row in logs] == [NOW + timedelta(minutes=20)]
    assert all(row.userId is None and row.userName == "System" for row in logs)
    changes = {key: (old, new) for key, old, new in logs[0].changes}
    assert changes["reservationState"] == ("held", "released")
    assert changes["paymentState"] == ("not_started", "closed")
    assert changes["source"] == (None, "reservation_expiry")
    raw = json.dumps([row.changes for row in logs], ensure_ascii=False)
    private_values = [intent.cart.buyerEmail, intent.accessToken, token_hash]
    private_values.extend(value for visitor in intent.cart.items for value in (visitor.personName, visitor.personLink))
    assert all(value not in raw for value in private_values)


def test_replay_keeps_quote_and_deadline_after_price_stock_and_sale_changes(db_session: Session, sales_context: SalesContext):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.sale import Sale
    from data.ticket_type import TicketType

    context = sales_context
    intent = _intent(context, _cart(context, promo="ДРУГ-20"))
    original = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    variant = TicketType.get(context.type_ids[0], for_update=True, db_sess=db_session)
    variant.price = 900
    variant.quantity = 0
    variant.onlineSaleEnabled = False
    Sale.get(context.sale_id, for_update=True, db_sess=db_session).enabled = False
    db_session.commit()
    repeated = reserve_order(context.sale_key, intent, config=replace(context.config, enabled=False), now=NOW + timedelta(hours=1))
    assert repeated == original
    assert Order.query(db_sess=db_session).count() == 1


@pytest.mark.parametrize("change", ["buyer", "visitor", "link", "quote", "promo"])
def test_same_key_rejects_changed_intention(db_session: Session, sales_context: SalesContext, change: str):
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context))
    reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    changed = intent
    if change == "buyer":
        changed = replace(intent, cart=make_cart("another@example.test", intent.cart.items, intent.cart.promoCode))
    elif change in ("visitor", "link"):
        original = intent.cart.items[0]
        item = make_visitor(
            original.clientItemId,
            original.typeId,
            "Different visitor" if change == "visitor" else original.personName,
            "different" if change == "link" else original.personLink,
        )
        changed = replace(intent, cart=make_cart(intent.cart.buyerEmail, (item,), intent.cart.promoCode))
    elif change == "quote":
        changed = replace(intent, quoteHash="f" * 64)
    else:
        changed = replace(intent, cart=make_cart(intent.cart.buyerEmail, intent.cart.items, "ДРУГ-20"))
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, changed, config=context.config, now=NOW)
    assert error.value.code == "idempotency_conflict" and error.value.status == 409
    assert Order.query(db_sess=db_session).count() == 1


def test_guest_secret_and_access_expiry_protect_status_and_replay(sales_context: SalesContext):
    context = sales_context
    intent = _intent(context, _cart(context))
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    status = get_order_status(result["orderRef"], intent.accessToken, now=NOW)
    assert set(status) == {"orderRef", "orderNumber", "expiresAt", "accessExpiresAt", "reservationState", "paymentState", "fulfillmentState",
                           "deliveryState", "total", "currency", "attentionCode"}
    for token in ("b" * 64, "bad", "", "A" * 64):
        with pytest.raises(PublicError) as error:
            get_order_status(result["orderRef"], token, now=NOW)
        assert error.value.status == 404
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, replace(intent, accessToken="b" * 64), config=context.config, now=NOW)
    assert error.value.status == 404
    with pytest.raises(PublicError) as error:
        get_order_status(result["orderRef"], intent.accessToken, now=NOW + timedelta(days=1))
    assert error.value.status == 404


def test_changed_partial_discount_requires_confirmation_without_reserving(db_session: Session, sales_context: SalesContext):
    from data.sales.order import Order
    from data.sales.order import OrderItem

    context = sales_context
    cart = _cart(context, type_ids=(context.type_ids[0], context.type_ids[1]), promo="ДРУГ-20")
    old_intent = _intent(context, cart)
    other = _intent(context, _cart(context, promo="ДРУГ-20"))
    reserve_order(context.sale_key, other, config=context.config, now=NOW)
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, old_intent, config=context.config, now=NOW)
    assert error.value.status == 409 and error.value.code == "quote_changed"
    new_quote = error.value.details["quote"]
    assert new_quote["discountedCount"] == 1 and new_quote["total"] == 340
    assert new_quote["promoLimited"] is True
    assert [item["promoApplied"] for item in new_quote["items"]] == [False, True]
    assert Order.query(db_sess=db_session).count() == 1 and OrderItem.query(db_sess=db_session).count() == 1
    accepted = reserve_order(context.sale_key, replace(old_intent, quoteHash=new_quote["quoteHash"]), config=context.config, now=NOW)
    assert accepted["total"] == 340


@pytest.mark.parametrize("invalid", ["foreign", "disabled", "zero_price", "stock", "duplicate", "too_many"])
def test_invalid_cart_is_atomic(db_session: Session, sales_context: SalesContext, invalid: str):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.ticket_type import TicketType

    context = sales_context
    cart = _cart(context, type_ids=(context.type_ids[0], context.type_ids[1]))
    intent = _intent(context, cart)
    if invalid in ("disabled", "zero_price", "stock"):
        Event.get(context.event_id, for_update=True, db_sess=db_session)
        variant = TicketType.get(context.type_ids[1], for_update=True, db_sess=db_session)
        if invalid == "disabled":
            variant.onlineSaleEnabled = False
        elif invalid == "zero_price":
            variant.price = 0
        else:
            variant.quantity = 0
        db_session.commit()
    elif invalid == "foreign":
        invalid_visitor = make_visitor(cart.items[1].clientItemId, 2**30, cart.items[1].personName)
        intent = replace(intent, cart=make_cart(cart.buyerEmail, (cart.items[0], invalid_visitor)))
    elif invalid == "duplicate":
        intent = replace(intent, cart=make_cart(cart.buyerEmail, (cart.items[0], cart.items[0])))
    else:
        intent = replace(intent, cart=_cart(context, type_ids=(context.type_ids[0],) * 21))
    with pytest.raises(PublicError):
        reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert Order.query(db_sess=db_session).count() == 0
    assert OrderItem.query(db_sess=db_session).count() == 0


def test_twenty_positions_and_fixed_discount_floor_are_supported(db_session: Session, sales_context: SalesContext):
    from data.event import Event
    from data.sales.promo import PromoCode

    context = sales_context
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    promo = PromoCode.get(context.promo_id, for_update=True, db_sess=db_session)
    promo.kind, promo.value, promo.maxUses = "fixed", 10_000, 20
    db_session.commit()
    cart = _cart(context, type_ids=(context.type_ids[0],) * 20, promo="ДРУГ-20")
    result = reserve_order(context.sale_key, _intent(context, cart), config=context.config, now=NOW)
    assert result["total"] == 20 and result["discountedCount"] == 20
    assert all(item["finalPrice"] == 1 and item["discountAmount"] == 99 for item in result["items"])


def test_unstarted_expiry_releases_capacity_and_promo_once(db_session: Session, sales_context: SalesContext):
    from services.sales.capacity import get_capacity_counts
    from data.event import Event
    from data.sales.order import Order
    from data.sales.promo import PromoCode

    context = sales_context
    intent = _intent(context, _cart(context, promo="ДРУГ-20"))
    reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    order = Order.query(db_sess=db_session).one()
    assert expire_order(order.id, now=NOW + timedelta(minutes=19)) is False
    assert expire_order(order.id, now=NOW + timedelta(minutes=20)) is True
    assert expire_order(order.id, now=NOW + timedelta(minutes=21)) is False
    db_session.expire_all()
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    promo = PromoCode.get(context.promo_id, for_update=True, db_sess=db_session)
    assert get_capacity_counts(event, [context.type_ids[0]])[context.type_ids[0]].reserved == 0
    assert promo.usage(event) == {"paid": 0, "held": 0, "remaining": 2}
    assert Order.get(order.id, for_update=True, db_sess=db_session).reservationState.value == "released"


def test_failed_expiry_rolls_back_state_and_audit_together(db_session: Session, sales_context: SalesContext, monkeypatch):
    import services.sales.orders as commands
    from data.sales.order import Order

    context = sales_context
    reserve_order(context.sale_key, _intent(context, _cart(context)), config=context.config, now=NOW)
    order_id = Order.query(db_sess=db_session).one().id
    real_queue = commands.queue_catalog_update

    def fail_after_flush(*args, **kwargs):
        real_queue(*args, **kwargs)
        raise RuntimeError("Simulated expiry failure after flush")

    with monkeypatch.context() as patch:
        patch.setattr(commands, "queue_catalog_update", fail_after_flush)
        with pytest.raises(RuntimeError, match="Simulated expiry failure"):
            expire_order(order_id, now=NOW + timedelta(minutes=20))
    db_session.rollback()
    assert Order.get(order_id, db_sess=db_session).reservationState.value == "held"
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order_id).count() == 0
    assert expire_order(order_id, now=NOW + timedelta(minutes=21)) is True
    db_session.rollback()
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order_id).count() == 1


@pytest.mark.parametrize("committed", [False, True])
def test_expiry_retry_after_unknown_commit_does_not_duplicate_audit(
    db_session: Session, sales_context: SalesContext, monkeypatch, committed: bool,
):
    from bafser import db_session as session_factory
    from data.sales.order import Order

    context = sales_context
    reserve_order(context.sale_key, _intent(context, _cart(context)), config=context.config, now=NOW)
    order_id = Order.query(db_sess=db_session).one().id
    real_factory = session_factory.create_session
    injected = False

    def unreliable_factory():
        nonlocal injected
        session = real_factory()
        if not injected:
            injected = True
            real_commit = session.commit

            def commit_without_acknowledgement():
                if committed:
                    real_commit()
                else:
                    session.rollback()
                raise DBAPIError("COMMIT", None, RuntimeError("simulated lost acknowledgement"), connection_invalidated=True)

            monkeypatch.setattr(session, "commit", commit_without_acknowledgement)
        return session

    monkeypatch.setattr(session_factory, "create_session", unreliable_factory)
    with pytest.raises(DBAPIError):
        expire_order(order_id, now=NOW + timedelta(minutes=20))
    db_session.rollback()
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order_id).count() == int(committed)
    assert expire_order(order_id, now=NOW + timedelta(minutes=21)) is not committed
    db_session.rollback()
    assert Order.get(order_id, db_sess=db_session).reservationState.value == "released"
    logs = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=order_id).all()
    assert len(logs) == 1
    assert logs[0].date == NOW + timedelta(minutes=20 if committed else 21)


@pytest.mark.parametrize("attempt_state", ["registering", "pending", "unknown", "closed", "paid"])
def test_expiry_never_releases_a_started_payment_by_clock_alone(
    db_session: Session, sales_context: SalesContext, attempt_state: str,
):
    from data.sales.jobs import BackgroundJob, JobKind
    from data.event import Event
    from data.sales.order import Order
    from data.sales.payment import PaymentAttempt
    from data.sales.states import PaymentState

    context = sales_context
    intent = _intent(context, _cart(context))
    reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    order = Order.query(for_update=True, db_sess=db_session).one()
    order_id = order.id
    db_session.add(PaymentAttempt(
        orderId=order.id, number=1, merchantOrderId=uuid4().hex, expectedAmountKopecks=10_000, createdAt=NOW,
        startRequestId=str(uuid4()), gatewayFingerprint=b"g" * 32,
        state=PaymentState(attempt_state), activeSlot=None if attempt_state in ("closed", "paid") else 1,
    ))
    # Even an inconsistent cached not_started order flag is insufficient proof.
    db_session.commit()
    assert expire_order(order_id, now=NOW + timedelta(hours=1)) is False
    db_session.rollback()
    assert Order.get(order_id, db_sess=db_session).reservationState.value == "held"
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment, referenceId=order_id).count() == 1


def test_unknown_commit_recovers_same_order_without_duplicate(db_session: Session, sales_context: SalesContext, monkeypatch):
    from bafser import db_session as session_factory
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context))
    real_factory = session_factory.create_session
    injected = False

    def unreliable_factory():
        nonlocal injected
        session = real_factory()
        if not injected:
            injected = True
            real_commit = session.commit

            def commit_without_acknowledgement():
                real_commit()
                raise DBAPIError("COMMIT", None, RuntimeError("simulated lost acknowledgement"), connection_invalidated=True)

            monkeypatch.setattr(session, "commit", commit_without_acknowledgement)
        return session

    monkeypatch.setattr(session_factory, "create_session", unreliable_factory)
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert reserve_order(context.sale_key, intent, config=context.config, now=NOW) == result
    assert Order.query(db_sess=db_session).count() == 1


def test_unconfirmed_failed_commit_requests_same_intention_retry(db_session: Session, sales_context: SalesContext, monkeypatch):
    from bafser import db_session as session_factory
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context))
    real_factory = session_factory.create_session
    injected = False

    def unreliable_factory():
        nonlocal injected
        session = real_factory()
        if not injected:
            injected = True

            def failed_commit():
                session.rollback()
                raise DBAPIError("COMMIT", None, RuntimeError("simulated lost connection"), connection_invalidated=True)

            monkeypatch.setattr(session, "commit", failed_commit)
        return session

    monkeypatch.setattr(session_factory, "create_session", unreliable_factory)
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert error.value.status == 503 and error.value.code == "order_retry_required"
    assert Order.query(db_sess=db_session).count() == 0
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    db_session.rollback()
    assert result["reservationState"] == "held" and Order.query(db_sess=db_session).count() == 1


@pytest.mark.parametrize("error_code", [1205, 1213])
def test_retryable_database_conflict_rolls_back_complete_intention(
    db_session: Session, sales_context: SalesContext, monkeypatch, error_code: int,
):
    from bafser import db_session as session_factory
    from data.sales.order import Order
    from data.sales.order import OrderItem

    context = sales_context
    intent = _intent(context, _cart(context))
    real_factory = session_factory.create_session
    injected = False

    def conflict_factory():
        nonlocal injected
        session = real_factory()
        if not injected:
            injected = True

            def conflicted_commit():
                raise OperationalError("COMMIT", None, RuntimeError(error_code, "simulated transaction conflict"))

            monkeypatch.setattr(session, "commit", conflicted_commit)
        return session

    monkeypatch.setattr(session_factory, "create_session", conflict_factory)
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    assert result["reservationState"] == "held"
    assert Order.query(db_sess=db_session).count() == 1 and OrderItem.query(db_sess=db_session).count() == 1


def test_administrator_can_stop_new_sales_without_revoking_hold(db_session: Session, admin: User, sales_context: SalesContext):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.sale import Sale

    context = sales_context
    intent = _intent(context, _cart(context))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    sale = Sale.get(context.sale_id, for_update=True, db_sess=db_session)
    version = sale.catalogVersion
    sale.set_enabled(admin, event, False)
    assert sale.catalogVersion == version + 1
    db_session.commit()
    assert reserve_order(context.sale_key, intent, config=context.config, now=NOW) == accepted
    with pytest.raises(PublicError) as error:
        quote_cart(context.sale_key, intent.cart, config=context.config, now=NOW)
    assert error.value.code == "sales_closed"
    db_session.rollback()
    assert Order.query(db_sess=db_session).one().reservationState == "held"


def test_first_order_response_matches_replay_at_fractional_database_time(db_session: Session, sales_context: SalesContext):
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW.replace(microsecond=900000))
    replay = reserve_order(context.sale_key, intent, config=context.config, now=NOW + timedelta(seconds=1))
    assert replay == accepted
    db_session.rollback()
    persisted = Order.query(db_sess=db_session).one()
    assert persisted.createdAt == NOW and persisted.expiresAt == NOW + timedelta(minutes=20)


@pytest.mark.parametrize("explicit_now", [False, True])
def test_reservation_deadline_starts_after_blocking_capacity_reads(
    db_session: Session, sales_context: SalesContext, monkeypatch, explicit_now: bool,
):
    import services.sales.orders as commands
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context))
    clock = {"value": NOW}
    original_locked_sale, original_capacity = commands._locked_sale, commands.get_capacity_counts

    def delayed_sale(*args, **kwargs):
        result = original_locked_sale(*args, **kwargs)
        clock["value"] += timedelta(minutes=10)
        return result

    def delayed_capacity(*args, **kwargs):
        result = original_capacity(*args, **kwargs)
        clock["value"] += timedelta(minutes=5)
        return result

    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["value"])
    monkeypatch.setattr(commands, "_locked_sale", delayed_sale)
    monkeypatch.setattr(commands, "get_capacity_counts", delayed_capacity)
    result = reserve_order(context.sale_key, intent, config=context.config, now=NOW if explicit_now else None)
    expected_created = NOW if explicit_now else NOW + timedelta(minutes=15)
    order = Order.query(db_sess=db_session).one()
    assert order.createdAt == expected_created
    assert order.expiresAt == expected_created + timedelta(minutes=20)
    assert result["expiresAt"] == order.expiresAt.isoformat(timespec="seconds") + "Z"


@pytest.mark.parametrize("operation", ["quote", "reserve"])
def test_promo_expiry_is_checked_after_usage_read_finishes(
    db_session: Session, sales_context: SalesContext, monkeypatch, operation: str,
):
    import services.sales.orders as commands
    from data.event import Event
    from data.sales.order import Order
    from data.sales.promo import PromoCode

    context = sales_context
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    PromoCode.get(context.promo_id, for_update=True, db_sess=db_session).expiresAt = NOW + timedelta(minutes=5)
    db_session.commit()
    intent = _intent(context, _cart(context, promo="ДРУГ-20"))
    clock = {"value": NOW}
    original_locked_sale, original_capacity, original_usage = commands._locked_sale, commands.get_capacity_counts, PromoCode.usage

    def delayed_sale(*args, **kwargs):
        result = original_locked_sale(*args, **kwargs)
        clock["value"] += timedelta(minutes=2)
        return result

    def delayed_capacity(*args, **kwargs):
        result = original_capacity(*args, **kwargs)
        clock["value"] += timedelta(minutes=2)
        return result

    def delayed_usage(self, *args, **kwargs):
        result = original_usage(self, *args, **kwargs)
        clock["value"] += timedelta(minutes=2)
        return result

    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["value"])
    monkeypatch.setattr(commands, "_locked_sale", delayed_sale)
    monkeypatch.setattr(commands, "get_capacity_counts", delayed_capacity)
    monkeypatch.setattr(PromoCode, "usage", delayed_usage)
    with pytest.raises(PublicError) as error:
        if operation == "quote":
            quote_cart(context.sale_key, intent.cart, config=context.config)
        else:
            reserve_order(context.sale_key, intent, config=context.config)
    assert error.value.code == "promo_unavailable"
    assert Order.query(db_sess=db_session).count() == 0


@pytest.mark.parametrize("with_promo", [False, True])
def test_retry_rechecks_clock_instead_of_reusing_first_attempt_time(
    db_session: Session, sales_context: SalesContext, monkeypatch, with_promo: bool,
):
    from bafser import db_session as session_factory
    import services.sales.orders as commands
    from data.event import Event
    from data.sales.order import Order
    from data.sales.promo import PromoCode

    context = sales_context
    if with_promo:
        Event.get(context.event_id, for_update=True, db_sess=db_session)
        PromoCode.get(context.promo_id, for_update=True, db_sess=db_session).expiresAt = NOW + timedelta(minutes=10)
        db_session.commit()
    intent = _intent(context, _cart(context, promo="ДРУГ-20" if with_promo else ""))
    clock = {"value": NOW}
    real_factory, injected = session_factory.create_session, False

    def conflicting_factory():
        nonlocal injected
        session = real_factory()
        if not injected:
            injected = True

            def conflicted_commit():
                clock["value"] = NOW + timedelta(minutes=30)
                raise OperationalError("COMMIT", None, RuntimeError(1213, "simulated transaction conflict"))

            monkeypatch.setattr(session, "commit", conflicted_commit)
        return session

    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["value"])
    monkeypatch.setattr(session_factory, "create_session", conflicting_factory)
    if with_promo:
        with pytest.raises(PublicError) as error:
            reserve_order(context.sale_key, intent, config=context.config)
        assert error.value.code == "promo_unavailable"
        assert Order.query(db_sess=db_session).count() == 0
    else:
        result = reserve_order(context.sale_key, intent, config=context.config)
        order = Order.query(db_sess=db_session).one()
        assert order.createdAt == NOW + timedelta(minutes=30)
        assert result["expiresAt"] == "2026-11-19T12:50:00Z"


def test_replay_does_not_extend_deadline_and_checks_access_after_wait(sales_context: SalesContext, monkeypatch):
    import services.sales.orders as commands

    context = sales_context
    intent = _intent(context, _cart(context))
    original = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    clock = {"value": NOW + timedelta(hours=1)}
    original_locked_sale = commands._locked_sale

    def delayed_sale(*args, **kwargs):
        result = original_locked_sale(*args, **kwargs)
        clock["value"] += timedelta(minutes=20)
        return result

    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["value"])
    monkeypatch.setattr(commands, "_locked_sale", delayed_sale)
    assert reserve_order(context.sale_key, intent, config=context.config) == original
    clock["value"] = NOW + timedelta(hours=23, minutes=50)
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, intent, config=context.config)
    assert error.value.status == 404


def test_status_checks_access_expiry_after_database_lookup(db_session: Session, sales_context: SalesContext, monkeypatch):
    from sqlalchemy import event as sql_event
    import services.sales.orders as commands

    context = sales_context
    intent = _intent(context, _cart(context))
    created = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    clock = {"value": NOW + timedelta(hours=23, minutes=59)}
    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["value"])
    engine = db_session.get_bind()

    def after_lookup(connection, cursor, statement, parameters, execution_context, executemany):
        if statement.lstrip().startswith("SELECT") and ('FROM "Order"' in statement or "FROM `Order`" in statement):
            clock["value"] = NOW + timedelta(days=1, minutes=1)

    sql_event.listen(engine, "after_cursor_execute", after_lookup)
    try:
        with pytest.raises(PublicError) as error:
            get_order_status(created["orderRef"], intent.accessToken)
        assert error.value.status == 404
    finally:
        sql_event.remove(engine, "after_cursor_execute", after_lookup)


def test_lowered_cart_limit_preserves_replay_and_guards_new_intentions(db_session: Session, sales_context: SalesContext):
    from data.sales.order import Order

    context = sales_context
    intent = _intent(context, _cart(context, type_ids=context.type_ids))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    reduced = replace(context.config, max_tickets=1)
    assert reserve_order(context.sale_key, intent, config=reduced, now=NOW) == accepted
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, replace(intent, accessToken="b" * 64), config=reduced, now=NOW)
    assert error.value.status == 404
    original = intent.cart.items[0]
    modified_item = make_visitor(original.clientItemId, original.typeId, "Changed", original.personLink)
    modified_cart = make_cart(intent.cart.buyerEmail, (modified_item, *intent.cart.items[1:]), intent.cart.promoCode)
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, replace(intent, cart=modified_cart), config=reduced, now=NOW)
    assert error.value.code == "idempotency_conflict"
    with pytest.raises(PublicError) as error:
        reserve_order(context.sale_key, replace(intent, requestId=str(uuid4())), config=reduced, now=NOW)
    assert error.value.code == "invalid_order_input"
    assert Order.query(db_sess=db_session).count() == 1
