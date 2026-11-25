from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from test_order_payments import PaymentCase, _attempt, _start
from test_order_payments import payment_case as payment_case
from test_sales_commands import NOW
from test_sales_commands import sales_context as sales_context

from data.background_job import BackgroundJob, JobKind

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session


ENDPOINT = "/api/public/sales/v1/payment-notifications"
PRIVATE_CANARY = "CALLBACK_PRIVATE_CANARY_5f01"


def _financial_state(session: Session, case: PaymentCase):
    from data.order import Order
    from data.payment_attempt import PaymentAttempt
    from data.ticket import Ticket

    session.rollback()
    order = Order.get(case.order_id, db_sess=session)
    attempts = PaymentAttempt.query(db_sess=session).filter_by(orderId=case.order_id).order_by(PaymentAttempt.id).all()
    return (
        order.paymentState.value, order.reservationState.value, order.fulfillmentState.value,
        order.deliveryState.value, order.paidAt, order.issuedAt, order.attentionCode,
        tuple((row.id, row.bankOrderId, row.state.value, row.paidAmountKopecks, row.refundedAmountKopecks, row.checkedAt) for row in attempts),
        Ticket.query(db_sess=session).count(),
    )


def _reconcile_job(session: Session, case: PaymentCase) -> BackgroundJob:
    session.rollback()
    return BackgroundJob.query(db_sess=session).filter_by(kind=JobKind.reconcile_payment, referenceId=case.order_id).one()


@pytest.mark.parametrize("gateway_enabled", [False, True])
def test_notifications_are_anonymous_durable_hints_with_coalesced_generations(
    client, app: Flask, db_session: Session, payment_case: PaymentCase, monkeypatch, gateway_enabled: bool,
):
    case = payment_case
    _start(case)
    bank_id = _attempt(db_session, case).bankOrderId
    before = _financial_state(db_session, case)
    generation = _reconcile_job(db_session, case).generation
    if not gateway_enabled:
        monkeypatch.setitem(app.extensions, "sales_gateway", None)
        monkeypatch.setitem(app.config, "SALES_CONFIG", replace(case.context.config, enabled=False, public_origin=None))
    client.set_cookie("access_token_cookie", "invalid-staff-cookie")
    responses = [client.post(ENDPOINT, json={"bankOrderId": bank_id}) for _ in range(2)]
    unknown = client.post(ENDPOINT, json={"bankOrderId": str(uuid4())})
    assert all(response.status_code == 202 for response in [*responses, unknown])
    assert responses[0].get_data() == responses[1].get_data() == unknown.get_data()
    for response in [*responses, unknown]:
        assert response.cache_control.no_store and response.cache_control.private
        assert not response.headers.getlist("Set-Cookie")
    assert _reconcile_job(db_session, case).generation == generation + 2
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment).count() == 1
    assert _financial_state(db_session, case) == before
    assert len(case.gateway.register_calls) == 1 and case.gateway.status_calls == []


def test_unknown_notification_creates_no_reconciliation_or_financial_fact(
    client, db_session: Session, payment_case: PaymentCase,
):
    case = payment_case
    before = _financial_state(db_session, case)
    unknown_id = str(uuid4())
    response = client.post(ENDPOINT, json={"bankOrderId": unknown_id})
    assert response.status_code == 202 and unknown_id not in response.get_data(as_text=True)
    assert _financial_state(db_session, case) == before
    assert BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment).count() == 0
    assert case.gateway.register_calls == [] and case.gateway.status_calls == []


@pytest.mark.parametrize("invalid", ["financial_keys", "malformed", "oversize", "non_json", "bank_id"])
def test_invalid_notification_cannot_change_jobs_or_financial_state(
    client, db_session: Session, payment_case: PaymentCase, invalid: str,
):
    case = payment_case
    _start(case)
    bank_id = _attempt(db_session, case).bankOrderId
    before = _financial_state(db_session, case)
    generation = _reconcile_job(db_session, case).generation
    if invalid == "financial_keys":
        response = client.post(ENDPOINT, json={
            "bankOrderId": bank_id, "paidAmountKopecks": case.total_kopecks, "buyerEmail": PRIVATE_CANARY,
        })
    elif invalid == "malformed":
        response = client.post(ENDPOINT, data='{"bankOrderId":"' + PRIVATE_CANARY, content_type="application/json")
    elif invalid == "oversize":
        response = client.post(ENDPOINT, data='{"bankOrderId":"' + PRIVATE_CANARY + "x" * 8192 + '"}', content_type="application/json")
    elif invalid == "non_json":
        response = client.post(ENDPOINT, data=PRIVATE_CANARY, content_type="text/plain")
    else:
        response = client.post(ENDPOINT, json={"bankOrderId": "../../" + PRIVATE_CANARY})
    assert response.status_code == {"oversize": 413, "non_json": 415}.get(invalid, 400)
    assert PRIVATE_CANARY not in response.get_data(as_text=True)
    assert response.cache_control.no_store and not response.headers.getlist("Set-Cookie")
    assert _reconcile_job(db_session, case).generation == generation
    assert _financial_state(db_session, case) == before
    assert len(case.gateway.register_calls) == 1 and case.gateway.status_calls == []


def test_notification_rate_limit_has_retry_after_and_does_not_resignal_when_rejected(
    client, app: Flask, db_session: Session, payment_case: PaymentCase, monkeypatch,
):
    import utils.sales_rate_limit as rates

    case = payment_case
    _start(case)
    bank_id = _attempt(db_session, case).bankOrderId
    before = _financial_state(db_session, case)
    generation = _reconcile_job(db_session, case).generation
    monkeypatch.setitem(app.config, "SALES_CONFIG", replace(case.context.config, callback_rate=1))
    monkeypatch.setattr(rates, "get_datetime_utc", lambda: NOW)
    first = client.post(ENDPOINT, json={"bankOrderId": bank_id})
    assert first.status_code == 202
    for headers in ({}, {"X-Forwarded-For": "203.0.113.19"}):
        rejected = client.post(ENDPOINT, json={"bankOrderId": bank_id}, headers=headers)
        assert rejected.status_code == 429
        assert 1 <= int(rejected.headers["Retry-After"]) <= 60
        assert rejected.cache_control.no_store and not rejected.headers.getlist("Set-Cookie")
    assert _reconcile_job(db_session, case).generation == generation + 1
    assert _financial_state(db_session, case) == before
    assert len(case.gateway.register_calls) == 1 and case.gateway.status_calls == []


def test_notification_body_does_not_leak_to_reply_or_request_logs(client, app: Flask, payment_case: PaymentCase):
    response = client.post(ENDPOINT, json={"bankOrderId": PRIVATE_CANARY})
    assert response.status_code == 202
    assert PRIVATE_CANARY not in response.get_data(as_text=True)
    assert response.cache_control.no_store and response.cache_control.private
    assert not response.headers.getlist("Set-Cookie")
    loggers = [logging.getLogger(), *[item for item in logging.Logger.manager.loggerDict.values() if isinstance(item, logging.Logger)]]
    for logger in loggers:
        for handler in logger.handlers:
            handler.flush()
    for path in Path(app.config["TEST_STORAGE_ROOT"]).rglob("*.csv"):
        assert PRIVATE_CANARY not in path.read_text(encoding="utf-8")
    assert payment_case.gateway.register_calls == [] and payment_case.gateway.status_calls == []
