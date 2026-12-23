from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from bafser import PublicError
from fake_bank import FakeGateway
import pytest
from sqlalchemy import event as sql_event
from sqlalchemy.exc import DBAPIError, OperationalError
from test_sales_commands import NOW, SalesContext, _cart, _intent
from test_sales_commands import sales_context as sales_context

from services.sales.gateway import GatewayState
from services.sales.orders import expire_order, reserve_order

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

    from data.sales.payment import PaymentAttempt


def test_return_can_recover_a_bank_error_after_expiry(payment_case: PaymentCase):
    from services.sales.payments import check_order_payment

    case = payment_case
    _start(case)
    case.gateway.status_error = "bank_invalid_response"
    status = check_order_payment(case.order_ref, case.access_token, gateway=case.gateway, now=NOW)
    assert status["paymentState"] == "manual_review"
    case.gateway.status_error = None
    case.gateway.pay(case.gateway.register_calls[0].merchant_order_id)
    expired = NOW + timedelta(minutes=21)
    for _ in range(2):
        status = check_order_payment(case.order_ref, case.access_token, gateway=case.gateway, now=expired)
        assert status["paymentState"] == "paid" and "retryAttempt" not in status
    assert len(case.gateway.register_calls) == 1 and len(case.gateway.status_calls) == 2


@dataclass(frozen=True)
class PaymentCase:
    context: SalesContext
    order_ref: str
    order_id: int
    access_token: str
    request_id: str
    total_kopecks: int
    gateway: FakeGateway


@pytest.fixture
def payment_case(app: Flask, db_session: Session, sales_context: SalesContext, monkeypatch):
    from data.sales.order import Order
    import services.sales.payments as commands

    context = sales_context
    intent = _intent(context, _cart(context, type_ids=context.type_ids, promo="ДРУГ-20"))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    order_id = Order.query(db_sess=db_session).filter_by(publicRef=accepted["orderRef"]).one().id
    db_session.rollback()
    gateway = FakeGateway()
    monkeypatch.setitem(app.config, "SALES_CONFIG", context.config)
    monkeypatch.setitem(app.extensions, "sales_gateway", gateway)
    monkeypatch.setattr(commands, "get_datetime_utc", lambda: NOW)
    with app.app_context():
        yield PaymentCase(context, accepted["orderRef"], order_id, intent.accessToken, str(uuid4()), accepted["total"] * 100, gateway)


def _start(case: PaymentCase, *, request_id: str | None = None, now=NOW):
    from services.sales.payments import start_order_payment

    return start_order_payment(case.order_ref, case.access_token, request_id or case.request_id, gateway=case.gateway, now=now)


def _attempt(session: Session, case: PaymentCase) -> PaymentAttempt:
    from data.sales.payment import PaymentAttempt

    session.rollback()
    return PaymentAttempt.query(db_sess=session).filter_by(orderId=case.order_id).one()


def _order(session: Session, case: PaymentCase):
    from data.sales.order import Order

    session.rollback()
    return Order.get(case.order_id, db_sess=session)


@pytest.mark.parametrize("control", ["\x00", "\x1b", "\x7f"])
def test_bank_basket_normalizes_existing_variant_name_without_changing_snapshot(
    app: Flask, db_session: Session, admin, sales_context: SalesContext, control: str,
):
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from services.sales.payments import start_order_payment
    from data.ticket_type import TicketType

    context = sales_context
    raw_name = f"Before{control}After"
    variant = TicketType.get(context.type_ids[0], db_sess=db_session)
    variant.update(admin, raw_name, variant.price, now=NOW)
    intent = _intent(context, _cart(context))
    accepted = reserve_order(context.sale_key, intent, config=context.config, now=NOW)
    order_id = Order.query(db_sess=db_session).filter_by(publicRef=accepted["orderRef"]).one().id
    db_session.rollback()
    gateway = FakeGateway()
    with app.app_context():
        result = start_order_payment(accepted["orderRef"], intent.accessToken, str(uuid4()), gateway=gateway, now=NOW)
    assert result["paymentUrl"] is not None and len(gateway.register_calls) == 1
    db_session.rollback()
    item = OrderItem.query(db_sess=db_session).filter_by(orderId=order_id).one()
    sent_item, = gateway.register_calls[0].items
    assert item.typeName == raw_name and sent_item.name == "Билет Before After 2026-12-01"
    assert sent_item.item_code == str(item.id) and sent_item.amount_kopecks == item.finalPrice * 100


@pytest.mark.parametrize("fail_after_audit", [False, True])
def test_manual_payment_recovery_audit_is_atomic_and_does_not_log_repeated_pending(
    db_session: Session, payment_case: PaymentCase, monkeypatch, fail_after_audit: bool,
):
    from bafser import Log
    from data.sales.order import Order
    import services.sales.payments as commands

    case = payment_case
    _start(case)
    case.gateway.status_error = "bank_invalid_response"
    assert commands.reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1)).status.value == "manual_review"
    order = _order(db_session, case)
    assert order.paymentState.value == "manual_review" and order.paidAt is None
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).count() == 1
    case.gateway.status_error = None
    if fail_after_audit:
        real_updated = Log.updated

        def fail_after_flush(*args, **kwargs):
            real_updated(*args, **kwargs)
            kwargs["db_sess"].flush()
            raise RuntimeError("Simulated recovery failure after audit flush")

        with monkeypatch.context() as patch:
            patch.setattr(Log, "updated", fail_after_flush)
            with pytest.raises(RuntimeError, match="Simulated recovery failure"):
                commands.reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
        order = _order(db_session, case)
        assert order.paymentState.value == "manual_review" and order.attentionCode == "bank_invalid_response"
        assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).count() == 1
    assert commands.reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2)).reconciliation_done is False
    order = _order(db_session, case)
    assert order.paymentState.value == "pending" and order.attentionCode is None and order.paidAt is None
    audit = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).order_by(Log.id).all()
    assert len(audit) == 2 and audit[-1].userId is None
    assert {key: (old, new) for key, old, new in audit[-1].changes} == {
        "paymentState": ("manual_review", "pending"), "attentionCode": ("bank_invalid_response", None), "source": (None, "bank_status"),
    }
    assert "buyer@example.test" not in repr(audit[-1].changes) and case.access_token not in repr(audit[-1].changes)
    assert commands.reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3)).reconciliation_done is False
    db_session.rollback()
    assert Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).count() == 2


def _intercept_payment_commit(monkeypatch, field: str, failure, *, predicate=None):
    from bafser import db_session as session_factory
    from data.sales.payment import PaymentAttempt

    real_factory = session_factory.create_session
    state = {"injected": False}

    def mutation(record):
        if not isinstance(record, PaymentAttempt):
            return False
        value = getattr(record, field)
        return value is not None if predicate is None else predicate(value)

    def unreliable_factory():
        session = real_factory()
        real_commit = session.commit
        seen = {"mutation": False}

        def track_mutation(flushing_session, flush_context, instances):
            records = list(flushing_session.new) + list(flushing_session.dirty)
            if any(mutation(record) for record in records):
                seen["mutation"] = True

        sql_event.listen(session, "before_flush", track_mutation)

        def commit():
            records = list(session.new) + list(session.dirty)
            changed = seen["mutation"] or any(mutation(record) for record in records)
            if changed and not state["injected"]:
                state["injected"] = True
                failure(session, real_commit)
            real_commit()

        monkeypatch.setattr(session, "commit", commit)
        return session

    monkeypatch.setattr(session_factory, "create_session", unreliable_factory)
    return state


def test_payment_start_commits_one_intent_and_immutable_bank_basket(db_session: Session, payment_case: PaymentCase):
    from data.sales.order import OrderItem
    from data.ticket import Ticket

    case = payment_case
    first = _start(case)
    attempt = _attempt(db_session, case)
    assert attempt.startRequestId == case.request_id
    assert attempt.gatewayFingerprint == bytes.fromhex(case.gateway.fingerprint)
    assert attempt.dispatchedAt == NOW
    assert attempt.expectedAmountKopecks == case.total_kopecks
    assert first["paymentUrl"] == case.gateway.payment_url(attempt.bankOrderId)
    assert first["reservationState"] == "held"
    assert set(first) == {"orderRef", "paymentState", "reservationState", "expiresAt", "paymentUrl", "attentionCode"}
    items = OrderItem.query(db_sess=db_session).filter_by(orderId=case.order_id).order_by(OrderItem.position).all()
    dispatched = case.gateway.register_calls[0]
    assert dispatched.amount_kopecks == case.total_kopecks
    assert dispatched.buyer_email == "buyer@example.test" and dispatched.currency == "RUB"
    assert dispatched.expires_at == NOW + timedelta(minutes=20)
    assert [(item.position_id, item.item_code, item.amount_kopecks) for item in dispatched.items] == [
        (str(item.position), str(item.id), item.finalPrice * 100) for item in items
    ]
    assert Ticket.query(db_sess=db_session).count() == 0
    assert _start(case) == {**first, "paymentUrl": None}
    assert len(case.gateway.register_calls) == 1


def test_oversized_bank_url_is_rejected_before_storage_even_if_gateway_accepts_it(
    db_session: Session, payment_case: PaymentCase, monkeypatch,
):
    case = payment_case
    register = case.gateway.register

    def oversized_registration(intent):
        result = register(intent)
        return replace(result, payment_url=result.payment_url + "&pad=" + "x" * 2050)

    monkeypatch.setattr(case.gateway, "register", oversized_registration)
    monkeypatch.setattr(case.gateway, "validate_payment_url", lambda *args: True)
    result = _start(case)
    assert result["paymentUrl"] is None and result["paymentState"] == "manual_review"
    assert result["reservationState"] == "held" and result["attentionCode"] == "payment_registration_mismatch"
    attempt = _attempt(db_session, case)
    assert attempt.dispatchedAt == NOW and attempt.bankOrderId is None and attempt.paymentUrl is None
    assert attempt.paidAmountKopecks == attempt.refundedAmountKopecks == 0
    assert _start(case)["paymentUrl"] is None and len(case.gateway.register_calls) == 1


def test_payment_intent_and_dispatch_are_visible_before_bank_io(db_session: Session, payment_case: PaymentCase):
    from bafser import db_session as session_factory
    from data.sales.payment import PaymentAttempt

    case = payment_case
    seen = []

    def inspect_committed_intent(intent):
        with session_factory.create_session() as reader:
            attempt = PaymentAttempt.query(db_sess=reader).filter_by(merchantOrderId=intent.merchant_order_id).one()
            seen.append((attempt.orderId, attempt.startRequestId, attempt.dispatchedAt, attempt.expectedAmountKopecks))

    case.gateway.before_register = inspect_committed_intent
    _start(case)
    assert seen == [(case.order_id, case.request_id, NOW, case.total_kopecks)]


def test_another_payment_key_cannot_register_a_second_bank_order(db_session: Session, payment_case: PaymentCase):
    from data.sales.payment import PaymentAttempt

    case = payment_case
    _start(case)
    with pytest.raises(PublicError) as error:
        _start(case, request_id=str(uuid4()))
    assert error.value.status == 409
    assert len(case.gateway.register_calls) == 1
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 1


def test_duplicate_bank_identity_marks_only_the_second_order_for_manual_review(
    db_session: Session, payment_case: PaymentCase, monkeypatch,
):
    from data.sales.order import Order
    from data.sales.payment import PaymentAttempt
    from services.sales.payments import start_order_payment
    from data.ticket import Ticket

    case = payment_case
    assert _start(case)["paymentUrl"] is not None
    first_attempt = _attempt(db_session, case)
    first_bank_id, first_merchant_id = first_attempt.bankOrderId, first_attempt.merchantOrderId
    assert first_bank_id is not None
    second_intent = _intent(case.context, _cart(case.context))
    second = reserve_order(case.context.sale_key, second_intent, config=case.context.config, now=NOW)
    db_session.rollback()
    second_order_id = Order.query(db_sess=db_session).filter_by(publicRef=second["orderRef"]).one().id
    second_key = str(uuid4())
    register = case.gateway.register

    def duplicate_identity(intent):
        result = register(intent)
        assert result.merchant_order_id != first_merchant_id
        return replace(result, bank_order_id=first_bank_id, payment_url=case.gateway.payment_url(first_bank_id))

    monkeypatch.setattr(case.gateway, "register", duplicate_identity)
    response = start_order_payment(second["orderRef"], second_intent.accessToken, second_key, gateway=case.gateway, now=NOW)
    assert response["paymentUrl"] is None and response["paymentState"] == "manual_review"
    assert response["attentionCode"] is not None
    repeated = start_order_payment(second["orderRef"], second_intent.accessToken, second_key, gateway=case.gateway, now=NOW)
    assert repeated["paymentUrl"] is None and len(case.gateway.register_calls) == 2
    db_session.rollback()
    first_attempt = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).one()
    second_attempt = PaymentAttempt.query(db_sess=db_session).filter_by(orderId=second_order_id).one()
    assert first_attempt.bankOrderId == first_bank_id and first_attempt.merchantOrderId == first_merchant_id
    assert second_attempt.bankOrderId != first_bank_id and second_attempt.merchantOrderId != first_merchant_id
    assert first_attempt.paidAmountKopecks == second_attempt.paidAmountKopecks == 0
    assert Order.get(case.order_id, db_sess=db_session).paymentState.value == "pending"
    assert Order.get(second_order_id, db_sess=db_session).reservationState.value == "held"
    assert Ticket.query(db_sess=db_session).count() == 0


@pytest.mark.parametrize("wrong", ["token", "reference"])
def test_payment_start_requires_the_order_secret(payment_case: PaymentCase, wrong: str):
    from services.sales.payments import start_order_payment

    case = payment_case
    with pytest.raises(PublicError) as error:
        start_order_payment(
            str(uuid4()) if wrong == "reference" else case.order_ref,
            "b" * 64 if wrong == "token" else case.access_token,
            case.request_id, gateway=case.gateway, now=NOW,
        )
    assert error.value.status == 404
    assert case.gateway.register_calls == []


def test_local_validation_does_not_commit_an_unusable_payment_intent(db_session: Session, payment_case: PaymentCase):
    from data.sales.payment import PaymentAttempt

    case = payment_case
    case.gateway.registration_enabled = False
    with pytest.raises(PublicError) as error:
        _start(case)
    assert error.value.status == 503
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 0
    assert case.gateway.register_calls == []
    assert expire_order(case.order_id, now=NOW + timedelta(minutes=20)) is True


def test_expired_unstarted_order_cannot_start_payment(db_session: Session, payment_case: PaymentCase):
    from data.sales.payment import PaymentAttempt

    case = payment_case
    with pytest.raises(PublicError) as error:
        _start(case, now=NOW + timedelta(minutes=20))
    assert error.value.status == 409
    assert case.gateway.register_calls == []
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 0


def test_expired_payment_replay_hides_link_without_registering_or_releasing_started_hold(
    db_session: Session, payment_case: PaymentCase,
):
    case = payment_case
    first = _start(case)
    assert first["paymentUrl"] is not None
    bank_id = _attempt(db_session, case).bankOrderId
    replay = _start(case, now=NOW + timedelta(minutes=21))
    assert replay["paymentUrl"] is None and replay["expiresAt"] == first["expiresAt"]
    assert replay["reservationState"] == "held"
    assert expire_order(case.order_id, now=NOW + timedelta(minutes=21)) is False
    attempt = _attempt(db_session, case)
    assert attempt.bankOrderId == bank_id and attempt.dispatchedAt == NOW and attempt.paidAmountKopecks == 0
    assert _order(db_session, case).reservationState.value == "held"
    assert len(case.gateway.register_calls) == 1


@pytest.mark.parametrize(("action_code", "usable"), [(-100, True), (-2007, False)])
def test_resume_requires_a_payable_bank_response(db_session: Session, payment_case: PaymentCase, action_code: int, usable: bool):
    from services.sales.payments import start_order_payment

    case = payment_case
    initial = _start(case)
    merchant = _attempt(db_session, case).merchantOrderId
    case.gateway.set_observation(merchant, replace(
        case.gateway.observation(merchant), provider_order_status=0, provider_payment_state="CREATED", provider_action_code=action_code,
    ))
    result = start_order_payment(case.order_ref, case.access_token, case.request_id, gateway=case.gateway, now=NOW, resume=True)
    assert result["paymentUrl"] == (initial["paymentUrl"] if usable else None)
    assert result["reservationState"] == "held"
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 1


def _decline(case: PaymentCase, action: int = 71015) -> str:
    _start(case)
    merchant = case.gateway.register_calls[0].merchant_order_id
    case.gateway.set_observation(merchant, replace(
        case.gateway.observation(merchant), state=GatewayState.declined, provider_order_status=6,
        provider_payment_state="DECLINED", provider_action_code=action,
    ))
    return merchant


def _resume(case: PaymentCase, attempt: int = 0, seconds: int = 1):
    from services.sales.payments import start_order_payment

    return start_order_payment(
        case.order_ref, case.access_token, case.request_id, gateway=case.gateway,
        now=NOW + timedelta(seconds=seconds), resume=True, retry_attempt=attempt,
    )


@pytest.mark.parametrize("action", [-2014, 71015, -2013, 1115, 65432])
def test_decline_releases_only_after_a_fresh_post_expiry_check(payment_case: PaymentCase, action: int):
    from services.sales.payments import ReconcileStatus, reconcile_order_payment

    case = payment_case
    _decline(case, action)
    for minutes, expected in [(19, ReconcileStatus.pending), (20, ReconcileStatus.closed), (21, ReconcileStatus.closed)]:
        result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=minutes))
        assert result.status == expected
        assert result.reservation_state == ("held" if minutes < 20 else "released")
    assert len(case.gateway.register_calls) == 1


@pytest.mark.parametrize("action", [-2014, 71015, 4005])
def test_retry_keeps_order_and_expires_at_and_issues_only_once(db_session: Session, payment_case: PaymentCase, action: int):
    from services.sales.admin import find_orders, inspect_order
    from services.sales.orders import issue_order
    from services.sales.payments import ReconcileStatus, reconcile_order_payment

    case = payment_case
    merchant = _decline(case, action)
    first = _resume(case)
    assert first["paymentUrl"] is None and first["retryAttempt"] == 1
    second = _resume(case, 1)
    assert second["paymentUrl"] and second["expiresAt"] == first["expiresAt"]
    assert len(case.gateway.register_calls) == 2
    original, retry = case.gateway.register_calls
    assert original == replace(retry, merchant_order_id=merchant)
    assert original.merchant_order_id != retry.merchant_order_id
    assert len(case.gateway.status_calls) == 2  # Offer and explicit confirmation.
    assert all(call.merchant_order_id == merchant for call in case.gateway.status_calls)
    assert not _resume(case, 1, 8)["paymentUrl"]
    assert len(case.gateway.register_calls) == 2
    case.gateway.pay(retry.merchant_order_id)
    result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    assert result.status == ReconcileStatus.paid
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=3)).issued
    details = inspect_order(case.order_id)
    assert details and len(details["tickets"]) == len(original.items)
    assert [attempt["state"] for attempt in details["payments"]] == ["closed", "paid"]
    assert find_orders(f"#{case.order_id:08d}")[0]["id"] == case.order_id


def test_uncertain_decline_never_opens_another_form(payment_case: PaymentCase):
    case = payment_case
    _decline(case)
    assert _resume(case)["retryAttempt"] == 1
    case.gateway.status_error = "bank_unavailable"
    assert _resume(case, 1)["paymentUrl"] is None
    assert len(case.gateway.register_calls) == 1


def test_original_form_reopens_before_customer_confirms_retry(payment_case: PaymentCase):
    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1
    case.gateway.set_observation(merchant, replace(
        case.gateway.observation(merchant), state=GatewayState.pending, provider_order_status=0,
        provider_payment_state="CREATED", provider_action_code=-100,
    ))
    assert _resume(case, 1)["paymentUrl"]
    assert len(case.gateway.register_calls) == 1


def test_payment_completed_while_user_was_confirming_retry(payment_case: PaymentCase):
    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1
    case.gateway.pay(merchant)
    result = _resume(case, 1)
    assert result["paymentState"] == "paid" and result["paymentUrl"] is None
    assert len(case.gateway.register_calls) == 1


def test_callback_during_retry_requires_another_fresh_check(payment_case: PaymentCase):
    from services.sales.payments import signal_payment

    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1
    bank_id = case.gateway.observation(merchant).bank_order_id
    case.gateway.before_status = lambda _: signal_payment(bank_id, now=NOW + timedelta(seconds=2))
    assert _resume(case, 1, 2)["paymentUrl"] is None
    assert len(case.gateway.register_calls) == 1


def test_obsolete_retry_never_returns_a_previously_checked_form(payment_case: PaymentCase):
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _decline(case)
    assert _resume(case)["retryAttempt"] == 1 and _resume(case, 1)["paymentUrl"]
    merchant = case.gateway.register_calls[-1].merchant_order_id
    case.gateway.set_observation(merchant, replace(
        case.gateway.observation(merchant), provider_order_status=0, provider_payment_state="CREATED", provider_action_code=-100,
    ))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(seconds=3))
    case.gateway.pay(merchant)
    assert _resume(case, 1, 8)["paymentUrl"] is None
    assert len(case.gateway.register_calls) == 2


@pytest.mark.parametrize("interrupt", ["outage", "callback", "in_progress"])
def test_previous_callback_needs_a_fresh_status_and_recovers(payment_case: PaymentCase, interrupt: str):
    from services.sales.admin import find_orders, inspect_order
    from services.sales.gateway import GatewayError
    from services.sales.orders import IssueStatus, issue_order
    from services.sales.payments import ReconcileStatus, reconcile_order_payment, signal_payment

    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1 and _resume(case, 1)["paymentUrl"]
    old = case.gateway.observation(merchant)
    case.gateway.pay(case.gateway.register_calls[-1].merchant_order_id)
    now = NOW + timedelta(minutes=3)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=now).status == ReconcileStatus.paid
    assert signal_payment(old.bank_order_id, now=now)

    def interrupt_status(lookup):
        if lookup.merchant_order_id != merchant:
            return
        if interrupt == "callback":
            assert signal_payment(old.bank_order_id, now=now)
        elif interrupt == "in_progress":
            case.gateway.set_observation(merchant, replace(old, state=GatewayState.pending))
        else:
            raise GatewayError("bank_unavailable")

    case.gateway.before_status = interrupt_status
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=now).status == ReconcileStatus.pending
    assert issue_order(case.order_id, now=now).status == IssueStatus.not_ready
    details = inspect_order(case.order_id)
    assert details and "reconcile" in details["actions"] and "close-unpaid" not in details["actions"]
    assert "закрытой попытке" in str(details["guidance"])
    assert find_orders(case.order_ref, attention_only=True)
    case.gateway.before_status = None
    case.gateway.set_observation(merchant, old)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=now).status == ReconcileStatus.paid
    assert issue_order(case.order_id, now=now).issued


@pytest.mark.parametrize("confirmed", [True, False])
def test_current_money_during_previous_outage_keeps_its_verdict(db_session: Session, payment_case: PaymentCase, confirmed: bool):
    from services.sales.gateway import GatewayError
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment, signal_payment

    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1 and _resume(case, 1)["paymentUrl"]
    new = case.gateway.register_calls[-1].merchant_order_id
    initial = case.gateway.observation(new)
    case.gateway.pay(new)
    if not confirmed:
        case.gateway.set_observation(new, replace(case.gateway.observation(new), state=GatewayState.unknown))
    assert signal_payment(case.gateway.observation(merchant).bank_order_id, now=NOW)

    def interrupt_status(lookup):
        if lookup.merchant_order_id == merchant:
            raise GatewayError("bank_unavailable")

    case.gateway.before_status = interrupt_status
    now = NOW + timedelta(minutes=3)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=now)
    assert _order(db_session, case).paymentState.value == ("paid" if confirmed else "manual_review")
    assert not issue_order(case.order_id, now=now).issued
    case.gateway.before_status = None
    case.gateway.set_observation(new, initial)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=now)
    assert issue_order(case.order_id, now=now).issued is confirmed


def test_callback_during_resume_never_reuses_a_previously_verified_url(payment_case: PaymentCase):
    from services.sales.payments import signal_payment

    case = payment_case
    merchant = _decline(case)
    old = case.gateway.observation(merchant)
    case.gateway.set_observation(merchant, replace(
        old, state=GatewayState.pending, provider_order_status=0, provider_payment_state="CREATED", provider_action_code=-100,
    ))
    assert _resume(case)["paymentUrl"]
    case.gateway.set_observation(merchant, old)
    case.gateway.before_status = lambda _: signal_payment(old.bank_order_id, now=NOW)
    result = _resume(case, seconds=8)
    assert not result["paymentUrl"] and not result.get("retryAttempt")


def test_invalid_paid_response_requires_review_even_during_previous_outage(payment_case: PaymentCase):
    from services.sales.admin import inspect_order
    from services.sales.gateway import GatewayError
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment, signal_payment

    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1 and _resume(case, 1)["paymentUrl"]
    case.gateway.pay(case.gateway.register_calls[-1].merchant_order_id)
    now = NOW + timedelta(minutes=3)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=now)
    assert signal_payment(case.gateway.observation(merchant).bank_order_id, now=now)

    def interrupt_status(lookup):
        raise GatewayError("bank_unavailable" if lookup.merchant_order_id == merchant else "bank_invalid_response")

    case.gateway.before_status = interrupt_status
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=now)
    details = inspect_order(case.order_id)
    assert details and details["attentionCode"] == "bank_invalid_response"
    case.gateway.before_status = None
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=now)
    assert not issue_order(case.order_id, now=now).issued


def test_late_money_on_previous_registration_blocks_fulfillment(payment_case: PaymentCase):
    from services.sales.admin import inspect_order
    from services.sales.orders import issue_order
    from services.sales.payments import ReconcileStatus, reconcile_order_payment, signal_payment

    case = payment_case
    merchant = _decline(case)
    assert _resume(case)["retryAttempt"] == 1 and _resume(case, 1)["paymentUrl"]
    case.gateway.pay(merchant)
    case.gateway.pay(case.gateway.register_calls[-1].merchant_order_id)
    assert signal_payment(case.gateway.observation(merchant).bank_order_id, now=NOW)
    result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3))
    assert result.status == ReconcileStatus.manual_review and result.reason == "previous_payment_conflict"
    assert not issue_order(case.order_id, now=NOW + timedelta(minutes=4)).issued
    details = inspect_order(case.order_id)
    assert details and [item["paidKopecks"] for item in details["payments"]] == [case.total_kopecks] * 2
    assert details["actions"] == ["reconcile"]
    case.gateway.pay(merchant, refunded_kopecks=case.total_kopecks)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=5))
    details = inspect_order(case.order_id)
    assert details and details["payments"][0]["refundedKopecks"] == case.total_kopecks


def test_return_checks_decline_without_dispatching_or_blocking_retry(payment_case: PaymentCase):
    from services.sales.payments import check_order_payment

    case = payment_case
    _decline(case)
    assert case.gateway.register_calls[0].order_ref == case.order_ref
    status = check_order_payment(case.order_ref, case.access_token, gateway=case.gateway, now=NOW)
    assert status["retryAttempt"] == 1 and status["reservationState"] == "held"
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 1
    assert _resume(case, attempt=1)["paymentUrl"] is not None


def test_payment_check_never_dispatches_an_unstarted_order(payment_case: PaymentCase):
    from services.sales.payments import check_order_payment

    case = payment_case
    expired = NOW + timedelta(minutes=21)
    wrong_token = ("b" if case.access_token[0] != "b" else "c") + case.access_token[1:]
    with pytest.raises(PublicError, match="Заказ не найден"):
        check_order_payment(case.order_ref, wrong_token, gateway=case.gateway, now=expired)
    status = check_order_payment(case.order_ref, case.access_token, gateway=case.gateway, now=expired)
    assert status["paymentState"] == "not_started"
    assert case.gateway.register_calls == case.gateway.status_calls == []


def test_dispatch_rechecks_deadline_after_blocking_item_read(db_session: Session, payment_case: PaymentCase, monkeypatch):
    import services.sales.payments as commands

    case = payment_case
    clock = {"now": NOW + timedelta(minutes=19)}
    request = commands._request
    calls = 0

    def delayed_request(*args, **kwargs):
        nonlocal calls
        result = request(*args, **kwargs)
        calls += 1
        if calls == 2:
            clock["now"] += timedelta(minutes=2)
        return result

    monkeypatch.setattr(commands, "_request", delayed_request)
    monkeypatch.setattr(commands, "get_datetime_utc", lambda: clock["now"])
    result = _start(case, now=None)
    assert calls >= 2 and case.gateway.register_calls == []
    assert result["paymentUrl"] is None and result["reservationState"] == "released"
    attempt = _attempt(db_session, case)
    assert attempt.dispatchedAt is None and attempt.state.value == "closed"


@pytest.mark.parametrize("lost_after_store", [False, True])
def test_unknown_registration_holds_places_and_never_registers_again(
    db_session: Session, payment_case: PaymentCase, lost_after_store: bool,
):
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    if lost_after_store:
        case.gateway.register_error_after_store = "bank_unavailable"
    else:
        case.gateway.register_error_before_store = "bank_unavailable"
    first = _start(case)
    assert first["paymentUrl"] is None and first["reservationState"] == "held"
    merchant_id = _attempt(db_session, case).merchantOrderId
    assert _start(case)["reservationState"] == "held"
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=21)).reconciliation_done is False
    assert expire_order(case.order_id, now=NOW + timedelta(minutes=21)) is False
    assert _order(db_session, case).reservationState.value == "held"
    assert len(case.gateway.register_calls) == 1
    if lost_after_store:
        case.gateway.pay(merchant_id)
        assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=22)).reconciliation_done is True
        attempt = _attempt(db_session, case)
        assert attempt.bankOrderId == case.gateway.observation(merchant_id).bank_order_id
        assert attempt.paidAmountKopecks == case.total_kopecks
    else:
        assert _attempt(db_session, case).paidAmountKopecks == 0


def test_verified_payment_queues_one_atomic_ticket_issue(db_session: Session, payment_case: PaymentCase):
    from data.sales.jobs import BackgroundJob, JobKind
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1)).reconciliation_done is True
    assert _order(db_session, case).paidAt is not None
    assert Ticket.query(db_sess=db_session).count() == 0
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.issue_order, referenceId=case.order_id).count() == 1
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is True
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=3)).issued is True
    order = _order(db_session, case)
    assert order.reservationState.value == "consumed" and order.fulfillmentState.value == "issued"
    tickets = Ticket.query(db_sess=db_session).order_by(Ticket.id).all()
    assert len(tickets) == 3 and all(ticket.orderItemId is not None and ticket.createdById is None for ticket in tickets)
    assert len({ticket.code for ticket in tickets}) == 3
    assert sum(ticket.price for ticket in tickets) * 100 == case.total_kopecks
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.deliver_order, referenceId=case.order_id).count() == 1
    assert len(case.gateway.register_calls) == 1


def test_duplicate_notifications_only_signal_a_known_payment(db_session: Session, payment_case: PaymentCase):
    from data.sales.jobs import BackgroundJob, JobKind
    from services.sales.payments import signal_payment

    case = payment_case
    _start(case)
    bank_id = _attempt(db_session, case).bankOrderId
    assert signal_payment(bank_id, now=NOW) is True
    assert signal_payment(bank_id, now=NOW) is True
    assert signal_payment(str(uuid4()), now=NOW) is False
    db_session.rollback()
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment, referenceId=case.order_id).count() == 1
    assert case.gateway.status_calls == []


def test_stale_unpaid_status_cannot_undo_confirmed_payment(db_session: Session, payment_case: PaymentCase):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    stale = case.gateway.observation(merchant_id)
    case.gateway.pay(merchant_id)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    paid_at = _order(db_session, case).paidAt
    case.gateway.set_observation(merchant_id, stale)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    assert _order(db_session, case).paidAt == paid_at
    attempt = _attempt(db_session, case)
    assert attempt.paidAmountKopecks == case.total_kopecks and attempt.state.value == "paid"
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=3)).issued is True


def test_invalid_status_after_full_payment_preserves_money_and_blocks_unissued_tickets(
    db_session: Session, payment_case: PaymentCase,
):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1)).reconciliation_done is True
    paid_at = _order(db_session, case).paidAt
    assert paid_at is not None
    # A later incomplete refund response is not proof that issuance remains safe.
    case.gateway.status_error = "bank_invalid_response"
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    order = _order(db_session, case)
    assert order.paidAt == paid_at and order.reservationState.value == "held"
    assert order.fulfillmentState.value == "manual_review" and order.attentionCode is not None
    assert _attempt(db_session, case).paidAmountKopecks == case.total_kopecks
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=3)).issued is False
    db_session.rollback()
    assert Ticket.query(db_sess=db_session).count() == 0
    assert len(case.gateway.register_calls) == 1 and len(case.gateway.status_calls) == 2


@pytest.mark.parametrize("mismatch", ["merchant", "bank", "currency", "amount"])
def test_inconsistent_bank_identity_or_money_cannot_issue_or_release(
    db_session: Session, payment_case: PaymentCase, mismatch: str,
):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    attempt = _attempt(db_session, case)
    merchant_id, bank_id = attempt.merchantOrderId, attempt.bankOrderId
    case.gateway.pay(merchant_id)
    changes = {
        "merchant": {"merchant_order_id": uuid4().hex},
        "bank": {"bank_order_id": str(uuid4())},
        "currency": {"currency": "USD"},
        "amount": {"amount_kopecks": case.total_kopecks + 100},
    }[mismatch]
    case.gateway.set_observation(merchant_id, replace(case.gateway.observation(merchant_id), **changes))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is False
    order = _order(db_session, case)
    assert order.reservationState.value == "held" and order.attentionCode is not None
    attempt = _attempt(db_session, case)
    assert attempt.bankOrderId == bank_id and attempt.paidAmountKopecks == 0
    assert Ticket.query(db_sess=db_session).count() == 0


def test_partial_deposit_and_unknown_positive_facts_require_manual_review(db_session: Session, payment_case: PaymentCase):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    observation = replace(case.gateway.observation(merchant_id), paid_amount_kopecks=100, state=GatewayState.unknown)
    case.gateway.set_observation(merchant_id, observation)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    assert _attempt(db_session, case).paidAmountKopecks == 100
    order = _order(db_session, case)
    assert order.reservationState.value == "held" and order.attentionCode is not None
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is False


@pytest.mark.parametrize("changes", [
    {"paid_amount_kopecks": True},
    {"paid_amount_kopecks": 0.5},
    {"paid_amount_kopecks": -1},
    {"refunded_amount_kopecks": 1},
    {"amount_kopecks": 2**63},
    {"state": "paid"},
])
def test_malformed_bank_facts_cannot_enter_financial_history(
    db_session: Session, payment_case: PaymentCase, changes: dict,
):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.set_observation(merchant_id, replace(case.gateway.observation(merchant_id), **changes))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    attempt = _attempt(db_session, case)
    assert attempt.paidAmountKopecks == 0 and attempt.refundedAmountKopecks == 0
    order = _order(db_session, case)
    assert order.paidAt is None and order.reservationState.value == "held" and order.attentionCode is not None
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is False
    assert Ticket.query(db_sess=db_session).count() == 0


def test_unknown_full_deposit_is_recorded_but_cannot_issue(db_session: Session, payment_case: PaymentCase):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    case.gateway.set_observation(merchant_id, replace(case.gateway.observation(merchant_id), state=GatewayState.unknown))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    assert _attempt(db_session, case).paidAmountKopecks == case.total_kopecks
    order = _order(db_session, case)
    assert order.paidAt is not None and order.reservationState.value == "held"
    assert order.fulfillmentState.value == "manual_review" and order.attentionCode is not None
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is False


@pytest.mark.parametrize("full_refund", [False, True])
def test_refund_before_issue_keeps_financial_facts_but_blocks_tickets(
    db_session: Session, payment_case: PaymentCase, full_refund: bool,
):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    refunded_kopecks = case.total_kopecks if full_refund else 100
    case.gateway.pay(merchant_id, refunded_kopecks=refunded_kopecks)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    attempt = _attempt(db_session, case)
    assert attempt.paidAmountKopecks == case.total_kopecks and attempt.refundedAmountKopecks == refunded_kopecks
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is False
    order = _order(db_session, case)
    assert order.paidAt is not None and order.fulfillmentState.value == "manual_review"
    assert Ticket.query(db_sess=db_session).count() == 0


def test_refund_after_issue_does_not_delete_tickets_or_lose_refund_history(db_session: Session, payment_case: PaymentCase):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    paid = case.gateway.observation(merchant_id)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is True
    case.gateway.pay(merchant_id, refunded_kopecks=100)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3))
    case.gateway.set_observation(merchant_id, paid)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=4))
    assert _attempt(db_session, case).refundedAmountKopecks == 100
    assert Ticket.query(db_sess=db_session).count() == 3
    assert _order(db_session, case).fulfillmentState.value == "issued"


def test_refund_review_is_bound_to_the_amount_and_ticket_selection(db_session: Session, payment_case: PaymentCase):
    from services.sales.admin import find_orders, inspect_order, review_refund
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _start(case)
    merchant = _attempt(db_session, case).merchantOrderId
    db_session.rollback()

    def observe(refund):
        case.gateway.pay(merchant, refunded_kopecks=refund)
        reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3))

    def review(amount, deleted_ids):
        return review_refund(case.order_id, operator="Operator", amount=amount, deleted_ids=deleted_ids)

    observe(0)
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=4)).issued
    assert not review(100, [])
    observe(100)
    assert _order(db_session, case).get_status_data().get("refundState") == "partial"
    db_session.rollback()
    assert find_orders(case.order_ref, attention_only=True)
    details = inspect_order(case.order_id)
    assert details is not None and "review-refund" in details["actions"]
    assert not review(100, [12]) and not review(200, [])
    assert review(100, [])
    assert not review(100, [])
    observe(100)
    assert not find_orders(case.order_ref, attention_only=True)
    details = inspect_order(case.order_id, history=True)
    assert details is not None and "review-refund" not in details["actions"]
    assert "Operator" in str(details.get("history"))
    observe(case.total_kopecks)
    assert find_orders(case.order_ref, attention_only=True)
    assert _order(db_session, case).get_status_data().get("refundState") == "full"
    db_session.rollback()
    assert not review(100, []) and review(case.total_kopecks, [])


def test_only_proven_unpayable_status_releases_a_dispatched_order(db_session: Session, payment_case: PaymentCase):
    from services.sales.capacity import get_capacity_counts
    from data.event import Event
    from services.sales.payments import reconcile_order_payment

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    assert expire_order(case.order_id, now=NOW + timedelta(minutes=21)) is False
    case.gateway.close(merchant_id)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=21)).reconciliation_done is True
    assert _order(db_session, case).reservationState.value == "released"
    event = Event.get(case.context.event_id, for_update=True, db_sess=db_session)
    assert all(count.reserved == 0 for count in get_capacity_counts(event, case.context.type_ids).values())


def test_paid_after_confirmed_release_is_recorded_without_reacquiring_places(db_session: Session, payment_case: PaymentCase):
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.close(merchant_id)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=21))
    case.gateway.pay(merchant_id)
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=22))
    order = _order(db_session, case)
    assert order.paidAt is not None and order.reservationState.value == "released"
    assert order.paymentState.value in ("paid", "manual_review")
    assert order.fulfillmentState.value == "manual_review" and order.attentionCode is not None
    assert _attempt(db_session, case).paidAmountKopecks == case.total_kopecks
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=23)).issued is False
    assert Ticket.query(db_sess=db_session).count() == 0


def test_changed_gateway_profile_cannot_register_or_query_another_merchant(db_session: Session, payment_case: PaymentCase):
    from services.sales.payments import reconcile_order_payment, start_order_payment

    case = payment_case
    _start(case)
    other = FakeGateway(fingerprint="e" * 64)
    reconcile_order_payment(case.order_id, gateway=other, now=NOW + timedelta(minutes=1))
    try:
        start_order_payment(case.order_ref, case.access_token, case.request_id, gateway=other, now=NOW + timedelta(minutes=1))
    except PublicError:
        pass
    assert other.register_calls == [] and other.status_calls == []
    assert _order(db_session, case).reservationState.value == "held"


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_intent_commit_recovers_only_the_same_payment_request(
    db_session: Session, payment_case: PaymentCase, monkeypatch, committed: bool,
):
    from data.sales.payment import PaymentAttempt

    case = payment_case

    def lose_acknowledgement(session, commit):
        if committed:
            commit()
        else:
            session.rollback()
        raise DBAPIError("COMMIT", None, RuntimeError("simulated lost intent acknowledgement"), connection_invalidated=True)

    state = _intercept_payment_commit(monkeypatch, "startRequestId", lose_acknowledgement)
    if committed:
        assert _start(case)["paymentUrl"] is not None
    else:
        with pytest.raises(PublicError) as error:
            _start(case)
        assert error.value.status == 503
        assert case.gateway.register_calls == []
    assert state["injected"]
    replay = _start(case)
    assert replay["paymentState"] == "pending" and (replay["paymentUrl"] is None) is committed
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 1
    assert len(case.gateway.register_calls) == 1


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_dispatch_commit_does_not_send_an_unconfirmed_registration(
    db_session: Session, payment_case: PaymentCase, monkeypatch, committed: bool,
):
    from services.sales.payments import reconcile_order_payment

    case = payment_case

    def lose_acknowledgement(session, commit):
        if committed:
            commit()
        else:
            session.rollback()
        raise DBAPIError("COMMIT", None, RuntimeError("simulated lost dispatch acknowledgement"), connection_invalidated=True)

    state = _intercept_payment_commit(monkeypatch, "dispatchedAt", lose_acknowledgement)
    try:
        _start(case)
    except (PublicError, DBAPIError):
        pass
    assert state["injected"] and case.gateway.register_calls == []
    attempt = _attempt(db_session, case)
    assert (attempt.dispatchedAt is not None) is committed
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    assert len(case.gateway.register_calls) == (0 if committed else 1)
    assert _order(db_session, case).reservationState.value == "held"


@pytest.mark.parametrize("committed", [False, True])
def test_unknown_paid_fact_commit_does_not_repeat_bank_io_or_issue_twice(
    db_session: Session, payment_case: PaymentCase, monkeypatch, committed: bool,
):
    from data.sales.jobs import BackgroundJob, JobKind
    from services.sales.orders import issue_order
    from services.sales.payments import reconcile_order_payment
    from data.ticket import Ticket

    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)

    def lose_acknowledgement(session, commit):
        if committed:
            commit()
        else:
            session.rollback()
        raise DBAPIError("COMMIT", None, RuntimeError("simulated lost paid acknowledgement"), connection_invalidated=True)

    state = _intercept_payment_commit(monkeypatch, "paidAmountKopecks", lose_acknowledgement, predicate=lambda value: value > 0)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1)).reconciliation_done is True
    assert state["injected"] and len(case.gateway.register_calls) == 1 and len(case.gateway.status_calls) == 1
    order = _order(db_session, case)
    assert order.paidAt is not None
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.issue_order, referenceId=case.order_id).count() == 1
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=2)).issued is True
    assert issue_order(case.order_id, now=NOW + timedelta(minutes=3)).issued is True
    # The earlier fixture job read pins an RR snapshot; inspect the committed
    # issuer result in a fresh reader transaction.
    db_session.rollback()
    assert Ticket.query(db_sess=db_session).count() == 3


@pytest.mark.parametrize("error_code", [1205, 1213])
def test_database_retry_after_bank_registration_does_not_repeat_bank_io(payment_case: PaymentCase, monkeypatch, error_code: int):
    case = payment_case

    def conflict(session, commit):
        raise OperationalError("COMMIT", None, RuntimeError(error_code, "simulated result transaction conflict"))

    state = _intercept_payment_commit(monkeypatch, "bankOrderId", conflict)
    result = _start(case)
    assert state["injected"]
    assert result["paymentUrl"] is not None
    assert len(case.gateway.register_calls) == 1


@pytest.mark.parametrize("unsafe_url", ["https://other.example.test/pay", "https://bank.example.test/pay?mdOrder=another-order"])
def test_untrusted_or_misbound_payment_link_is_not_returned(payment_case: PaymentCase, monkeypatch, unsafe_url: str):
    case = payment_case
    register = case.gateway.register

    def wrong_link(intent):
        return replace(register(intent), payment_url=unsafe_url)

    monkeypatch.setattr(case.gateway, "register", wrong_link)
    assert _start(case)["paymentUrl"] is None
    assert _start(case)["paymentUrl"] is None
    assert len(case.gateway.register_calls) == 1


def test_fake_gateway_cannot_be_used_with_production_settings(app: Flask, db_session: Session, payment_case: PaymentCase, monkeypatch):
    from data.sales.payment import PaymentAttempt

    monkeypatch.setitem(app.config, "TESTING", False)
    with pytest.raises(PublicError) as error:
        _start(payment_case)
    assert error.value.status == 503
    assert payment_case.gateway.register_calls == []
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=payment_case.order_id).count() == 0


@pytest.mark.parametrize("unavailable", ["missing", "fake_in_production"])
def test_payment_http_does_not_create_intent_without_an_allowed_gateway(
    client, app: Flask, db_session: Session, payment_case: PaymentCase, monkeypatch, unavailable: str,
):
    from data.sales.payment import PaymentAttempt

    case = payment_case
    if unavailable == "missing":
        monkeypatch.setitem(app.extensions, "sales_gateway", None)
    else:
        monkeypatch.setitem(app.config, "TESTING", False)
    response = client.post(
        f"/api/public/sales/v1/orders/{case.order_ref}/payment", json={"requestId": case.request_id},
        headers={"Origin": case.context.config.public_origin, "Authorization": f"Bearer {case.access_token}"},
    )
    assert response.status_code == 503
    assert response.cache_control.no_store and response.cache_control.private
    assert not response.headers.getlist("Set-Cookie")
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 0
    assert case.gateway.register_calls == [] and case.gateway.status_calls == []


def test_payment_http_response_is_private_and_uses_only_order_access(client, payment_case: PaymentCase):
    case = payment_case
    response = client.post(
        f"/api/public/sales/v1/orders/{case.order_ref}/payment",
        json={"requestId": case.request_id},
        headers={"Origin": case.context.config.public_origin, "Authorization": f"Bearer {case.access_token}"},
    )
    assert response.status_code == 200
    assert response.cache_control.no_store and response.cache_control.private
    assert "Set-Cookie" not in response.headers
    data = response.get_json()
    assert data["paymentUrl"] is not None
    assert data["expiresAt"] == "2026-11-19T12:20:00Z"
    assert set(data) == {"orderRef", "paymentState", "reservationState", "expiresAt", "paymentUrl", "attentionCode"}
    raw = response.get_data(as_text=True)
    assert case.access_token not in raw and "buyer@example.test" not in raw and "Visitor" not in raw


def test_unknown_registration_http_returns_pending_without_repeating_registration(client, payment_case: PaymentCase):
    case = payment_case
    case.gateway.register_error_after_store = "bank_unavailable"
    for _ in range(2):
        response = client.post(
            f"/api/public/sales/v1/orders/{case.order_ref}/payment", json={"requestId": case.request_id},
            headers={"Origin": case.context.config.public_origin, "Authorization": f"Bearer {case.access_token}"},
        )
        assert response.status_code == 202
        assert response.cache_control.no_store and response.cache_control.private
        assert "Set-Cookie" not in response.headers
        data = response.get_json()
        assert data["paymentUrl"] is None and data["reservationState"] == "held"
    assert len(case.gateway.register_calls) == 1


@pytest.mark.parametrize("blocked", ["origin", "token", "payload"])
def test_invalid_payment_http_request_does_not_create_intent(client, db_session: Session, payment_case: PaymentCase, blocked: str):
    from data.sales.payment import PaymentAttempt

    case = payment_case
    headers = {"Origin": case.context.config.public_origin, "Authorization": f"Bearer {case.access_token}"}
    payload = {"requestId": case.request_id}
    if blocked == "origin":
        headers["Origin"] = "https://other.example.test"
    elif blocked == "token":
        headers.pop("Authorization")
    else:
        payload["private-canary"] = "buyer-secret-canary"
    response = client.post(f"/api/public/sales/v1/orders/{case.order_ref}/payment", json=payload, headers=headers)
    assert response.status_code == {"origin": 403, "token": 404, "payload": 400}[blocked]
    assert "buyer-secret-canary" not in response.get_data(as_text=True)
    assert case.gateway.register_calls == []
    db_session.rollback()
    assert PaymentAttempt.query(db_sess=db_session).filter_by(orderId=case.order_id).count() == 0
