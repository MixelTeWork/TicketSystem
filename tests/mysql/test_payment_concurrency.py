from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
import threading
from typing import TYPE_CHECKING
from uuid import uuid4

from bafser import PublicError, db_session as session_factory
from fake_bank import FakeGateway
import pytest
from sqlalchemy import text
from test_reservation_concurrency import NOW, ConcurrentSale, _intent
from test_reservation_concurrency import concurrent_sale as concurrent_sale

from services.sales.gateway import GatewayState
from services.sales.payments import reconcile_order_payment, start_order_payment
from services.sales.orders import expire_order, reserve_order

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session


pytestmark = pytest.mark.mysql


@pytest.fixture(autouse=True)
def require_mysql(app: Flask):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production MySQL payment locks and current reads")


@dataclass(frozen=True)
class PaymentPurchase:
    order_ref: str
    order_id: int
    access_token: str
    request_id: str


def _reserve(session: Session, context: ConcurrentSale) -> PaymentPurchase:
    from data.sales.order import Order

    intent = _intent(context)
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    order_id = Order.query(db_sess=session).filter_by(publicRef=accepted["orderRef"]).one().id
    session.rollback()
    return PaymentPurchase(accepted["orderRef"], order_id, intent.accessToken, str(uuid4()))


def _start(app: Flask, purchase: PaymentPurchase, gateway: FakeGateway, request_id: str):
    with app.app_context():
        try:
            return start_order_payment(purchase.order_ref, purchase.access_token, request_id, gateway=gateway, now=NOW)
        except PublicError as error:
            return error


@pytest.mark.parametrize("same_request", [False, True])
def test_inflight_registration_does_not_hold_locks_or_register_twice(
    app: Flask, db_session: Session, concurrent_sale: ConcurrentSale, same_request: bool,
):
    from data.sales.payment import PaymentAttempt

    purchase = _reserve(db_session, concurrent_sale)
    gateway = FakeGateway()
    entered, release = threading.Event(), threading.Event()

    def blocked_register(intent):
        entered.set()
        assert release.wait(timeout=30), "test did not release the fake registration"

    gateway.before_register = blocked_register
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_start, app, purchase, gateway, purchase.request_id)
        try:
            assert entered.wait(timeout=10)
            second_key = purchase.request_id if same_request else str(uuid4())
            second = pool.submit(_start, app, purchase, gateway, second_key).result(timeout=10)
        finally:
            release.set()
        first_result = first.result(timeout=10)
    assert isinstance(first_result, dict) and first_result["paymentUrl"] is not None
    if same_request:
        assert isinstance(second, dict) and second["paymentUrl"] is None
        assert second["reservationState"] == "held"
    else:
        assert isinstance(second, PublicError) and second.status == 409
    assert len(gateway.register_calls) == 1
    db_session.rollback()
    attempts = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=purchase.order_id).all()
    assert len(attempts) == 1 and attempts[0].dispatchedAt == NOW


def test_two_retry_requests_cannot_create_two_successors(app: Flask, db_session: Session, concurrent_sale: ConcurrentSale):
    from data.sales.payment import PaymentAttempt

    purchase = _reserve(db_session, concurrent_sale)
    gateway = FakeGateway()
    _start(app, purchase, gateway, purchase.request_id)
    merchant = gateway.register_calls[0].merchant_order_id
    gateway.set_observation(merchant, replace(
        gateway.observation(merchant), state=GatewayState.declined,
        provider_order_status=6, provider_payment_state="DECLINED", provider_action_code=71015,
    ))

    def resume(seconds: int, attempt: int):
        with app.app_context():
            return start_order_payment(
                purchase.order_ref, purchase.access_token, purchase.request_id, gateway=gateway, resume=True,
                now=NOW + timedelta(seconds=seconds), retry_attempt=attempt,
            )

    assert resume(1, 0)["retryAttempt"] == 1
    entered, release = threading.Event(), threading.Event()

    def blocked_lookup(lookup):
        if not entered.is_set():
            entered.set()
            assert release.wait(timeout=30)

    gateway.before_status = blocked_lookup
    with ThreadPoolExecutor(max_workers=1) as pool:
        delayed = pool.submit(resume, 2, 1)
        try:
            assert entered.wait(timeout=10)
            assert resume(9, 1)["paymentUrl"]
        finally:
            release.set()
        assert delayed.result(timeout=10)["paymentUrl"] is None
    assert len(gateway.register_calls) == 2
    assert len(gateway.status_calls) == 3  # Initial read and one fresh check per competing retry.
    db_session.rollback()
    attempts = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=purchase.order_id).order_by(PaymentAttempt.number).all()
    assert [item.activeSlot for item in attempts] == [None, 1]


def test_expiry_cannot_release_a_registration_while_bank_reply_is_inflight(
    app: Flask, db_session: Session, concurrent_sale: ConcurrentSale,
):
    from data.sales.order import Order

    purchase = _reserve(db_session, concurrent_sale)
    gateway = FakeGateway()
    entered, release = threading.Event(), threading.Event()

    def blocked_register(intent):
        entered.set()
        assert release.wait(timeout=30), "test did not release the fake registration"

    gateway.before_register = blocked_register
    with ThreadPoolExecutor(max_workers=1) as pool:
        started = pool.submit(_start, app, purchase, gateway, purchase.request_id)
        try:
            assert entered.wait(timeout=10)
            assert expire_order(purchase.order_id, now=NOW + timedelta(minutes=21)) is False
        finally:
            release.set()
        assert isinstance(started.result(timeout=10), dict)
    db_session.rollback()
    assert Order.get(purchase.order_id, db_sess=db_session).reservationState.value == "held"
    merchant_id = gateway.register_calls[0].merchant_order_id
    gateway.pay(merchant_id)
    with app.app_context():
        assert reconcile_order_payment(purchase.order_id, gateway=gateway, now=NOW + timedelta(minutes=22)).reconciliation_done is True
    db_session.rollback()
    order = Order.get(purchase.order_id, db_sess=db_session)
    assert order.paidAt is not None and order.reservationState.value == "held"
    assert len(gateway.register_calls) == 1


def test_reconciliation_uses_fresh_reads_inside_an_old_repeatable_read_snapshot(
    app: Flask, db_session: Session, concurrent_sale: ConcurrentSale,
):
    from data.sales.order import Order
    from data.sales.payment import PaymentAttempt

    purchase = _reserve(db_session, concurrent_sale)
    gateway = FakeGateway()
    assert isinstance(_start(app, purchase, gateway, purchase.request_id), dict)
    pending = Order.get(purchase.order_id, db_sess=db_session)
    assert pending.paymentState.value == "pending"
    attempt = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=purchase.order_id).one()
    gateway.pay(attempt.merchantOrderId)
    with app.app_context():
        assert reconcile_order_payment(purchase.order_id, gateway=gateway, now=NOW + timedelta(minutes=1)).reconciliation_done is True
    db_session.expire_all()
    assert Order.get(purchase.order_id, db_sess=db_session).paymentState.value == "pending"
    db_session.rollback()
    assert Order.get(purchase.order_id, db_sess=db_session).paymentState.value == "paid"
    assert len(gateway.register_calls) == 1 and len(gateway.status_calls) == 1


def test_bank_calls_run_after_financial_lock_transaction_has_finished(
    app: Flask, db_session: Session, concurrent_sale: ConcurrentSale,
):
    from data.event import Event

    purchase = _reserve(db_session, concurrent_sale)
    gateway = FakeGateway()
    observed = []

    def acquire_event_lock(phase: str):
        with session_factory.create_session() as reader:
            previous = int(reader.execute(text("SELECT @@SESSION.innodb_lock_wait_timeout")).scalar_one())
            try:
                reader.execute(text("SET SESSION innodb_lock_wait_timeout = :seconds"), {"seconds": 1})
                assert Event.get(concurrent_sale.event_id, for_update=True, db_sess=reader) is not None
                observed.append(phase)
            finally:
                reader.rollback()
                reader.execute(text("SET SESSION innodb_lock_wait_timeout = :seconds"), {"seconds": previous})
                reader.commit()

    gateway.before_register = lambda intent: acquire_event_lock("register")
    gateway.before_status = lambda lookup: acquire_event_lock("status")
    assert isinstance(_start(app, purchase, gateway, purchase.request_id), dict)
    gateway.pay(gateway.register_calls[0].merchant_order_id)
    with app.app_context():
        assert reconcile_order_payment(purchase.order_id, gateway=gateway, now=NOW + timedelta(minutes=1)).reconciliation_done is True
    assert observed == ["register", "status"]
