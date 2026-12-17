from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json

from bafser import Log, PublicError, db_session as session_factory
import pytest
from sqlalchemy import event as sql_event
from sqlalchemy.exc import OperationalError
from test_order_payments import PaymentCase, _attempt, _intercept_payment_commit, _order, _start
from test_order_payments import payment_case as payment_case
from test_sales_commands import NOW
from test_sales_commands import sales_context as sales_context
from test_sales_worker import worker_case as worker_case

from data.sales.jobs import BackgroundJob, JobKind, JobState
from data.sales.order import Order
from services.sales.orders import IssueStatus, issue_order
from services.sales.payments import ReconcileStatus, confirm_unpaid_closure, reconcile_order_payment, resolve_payment_review
from services.sales.gateway import GatewayState, ObservationReason
from data.sales.states import FulfillmentState, PaymentState, ReservationState
from services.sales.admin import find_orders, inspect_order
from data.ticket import Ticket


def _paid(case: PaymentCase, session):
    _start(case)
    merchant_id = _attempt(session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1)).status == ReconcileStatus.paid
    return merchant_id


def test_stale_and_fresh_paid_observations_cannot_clear_financial_review(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _paid(case, db_session)
    paid = case.gateway.observation(merchant_id)
    paid_at = _order(db_session, case).paidAt
    contradictory = replace(
        paid, state=GatewayState.unknown, uncertainty_reason=ObservationReason.inconsistent_status,
        provider_order_status=2, provider_action_code=0, provider_payment_state="CREATED",
    )
    case.gateway.set_observation(merchant_id, contradictory)
    result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    assert result.status == ReconcileStatus.manual_review and result.reason == "payment_inconsistent_status"
    stale = replace(paid, paid_amount_kopecks=0, state=GatewayState.pending)
    for minute, observation in ((3, stale), (4, paid)):
        case.gateway.set_observation(merchant_id, observation)
        result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=minute))
        assert result.status == ReconcileStatus.manual_review and result.reason == "payment_inconsistent_status"
        order = _order(db_session, case)
        attempt = _attempt(db_session, case)
        assert order.paidAt == paid_at and order.paymentState == attempt.state == PaymentState.manual_review
        assert order.fulfillmentState == FulfillmentState.manual_review and attempt.paidAmountKopecks == case.total_kopecks
    assert issue_order(case.order_id).status == IssueStatus.manual_review
    assert Ticket.query(db_sess=db_session).count() == 0


def test_chargeback_stays_visible_after_issue_and_a_later_plain_paid_response(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _paid(case, db_session)
    assert issue_order(case.order_id).issued
    issued_at = _order(db_session, case).issuedAt
    paid = case.gateway.observation(merchant_id)
    case.gateway.set_observation(merchant_id, replace(
        paid, state=GatewayState.unknown, disputed=True, uncertainty_reason=ObservationReason.disputed,
    ))
    result = reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3))
    assert result.status == ReconcileStatus.manual_review and result.reason == "payment_disputed"
    case.gateway.set_observation(merchant_id, paid)
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=4)).status == ReconcileStatus.manual_review
    assert _attempt(db_session, case).disputed is True
    order = _order(db_session, case)
    assert order.issuedAt == issued_at and order.fulfillmentState == FulfillmentState.issued
    assert Ticket.query(db_sess=db_session).count() == 3


def test_identical_bank_observations_do_not_duplicate_audit(db_session, payment_case: PaymentCase):
    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.set_observation(merchant_id, replace(
        case.gateway.observation(merchant_id), state=GatewayState.unknown,
        uncertainty_reason=ObservationReason.unsupported_status,
        provider_order_status=9, provider_action_code=17, provider_payment_state="NEW_STATUS",
    ))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    attempt = _attempt(db_session, case)
    assert (attempt.observationReason, attempt.providerOrderStatus, attempt.providerActionCode, attempt.providerPaymentState) == (
        "unsupported_status", 9, 17, "NEW_STATUS",
    )
    before = Log.query(db_sess=db_session).count()
    db_session.rollback()
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    db_session.rollback()
    assert Log.query(db_sess=db_session).count() == before


def test_manual_closure_of_unknown_registration_requires_and_preserves_bank_evidence(db_session, payment_case: PaymentCase):
    case = payment_case
    case.gateway.register_error_before_store = "bank_unavailable"
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=21)).status == ReconcileStatus.pending
    assert _order(db_session, case).reservationState == ReservationState.held
    result = confirm_unpaid_closure(
        case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_type="registration_absent",
        evidence_reference="Bank support case 123", now=NOW + timedelta(minutes=22),
    )
    assert result.status == ReconcileStatus.closed and result.reservation_state == "released"
    db_session.rollback()
    audit = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).order_by(Log.id.desc()).first()
    assert audit is not None
    changes = {entry[0]: entry[2] for entry in audit.changes}
    assert changes["source"] == "operator_bank_confirmation"
    assert changes["operator"] == "Developer" and changes["bankEvidenceRef"] == "Bank support case 123"
    before = Log.query(db_sess=db_session).count()
    db_session.rollback()
    assert confirm_unpaid_closure(
        case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_type="registration_absent",
        evidence_reference="Bank support case 123", now=NOW + timedelta(minutes=23),
    ).status == ReconcileStatus.closed
    db_session.rollback()
    assert Log.query(db_sess=db_session).count() == before


@pytest.mark.parametrize("condition", ["wrong_merchant", "early", "paid", "registered"])
def test_manual_closure_never_overrides_money_or_an_unverified_operation(db_session, payment_case: PaymentCase, condition: str):
    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    if condition == "paid":
        case.gateway.pay(merchant_id)
        reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=1))
    expected = {
        "wrong_merchant": "closure_attempt_mismatch", "early": "closure_order_not_expired",
        "paid": "closure_financial_facts", "registered": "closure_financial_facts",
    }[condition]
    with pytest.raises(PublicError) as error:
        confirm_unpaid_closure(
            case.order_id, merchant_order_id="a" * 32 if condition == "wrong_merchant" else merchant_id,
            operator="Developer", evidence_type="registration_absent" if condition == "registered" else "bank_closed",
            evidence_reference="Bank support case 123", now=NOW + timedelta(minutes=1 if condition == "early" else 21),
        )
    assert error.value.code == expected
    assert _order(db_session, case).reservationState == ReservationState.held


def test_console_search_and_history_show_linked_facts_without_guest_secrets(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _paid(case, db_session)
    assert issue_order(case.order_id).status == IssueStatus.issued
    assert issue_order(case.order_id).status == IssueStatus.already_issued
    attempt = _attempt(db_session, case)
    assert {row["id"] for row in find_orders(attempt.bankOrderId)} == {case.order_id}
    assert {row["id"] for row in find_orders(merchant_id)} == {case.order_id}
    assert {row["id"] for row in find_orders(group="paid")} == {case.order_id}
    assert {row["id"] for row in find_orders(group="undelivered")} == {case.order_id}
    assert not find_orders(group="held")
    assert not find_orders(group="paid", offset=1)
    report = inspect_order(case.order_id, history=True)
    assert report is not None and report["buyerEmail"] == "buyer@example.test"
    assert report["eventName"] == find_orders()[0]["eventName"]
    assert len(report["items"]) == len(report["tickets"]) == 3
    assert report["payments"][0]["paidKopecks"] == case.total_kopecks
    assert "history" in report and report["jobs"]
    serialized = json.dumps(report, ensure_ascii=False)
    assert case.access_token not in serialized and "gatewayFingerprint" not in serialized and "leaseToken" not in serialized


def test_job_duration_and_expired_lease_results_are_fenced(db_session):
    job = BackgroundJob.enqueue(JobKind.publish_catalog, 999, now=NOW, db_sess=db_session)
    first = BackgroundJob.claim(now=NOW, lease_seconds=10, db_sess=db_session)
    assert first is not None
    assert (job.lastStartedAt, job.lastFinishedAt, job.lastDurationMs) == (NOW, None, None)
    db_session.commit()
    second = BackgroundJob.claim(now=NOW + timedelta(seconds=10), db_sess=db_session)
    assert second is not None
    db_session.commit()
    assert not BackgroundJob.complete(first, now=NOW + timedelta(seconds=11), duration_ms=999, db_sess=db_session)
    assert BackgroundJob.fail(second, now=NOW + timedelta(seconds=12), error_code="render_failed", duration_ms=1234, db_sess=db_session)
    db_session.commit()
    saved = BackgroundJob.get(job.id, db_sess=db_session)
    assert saved.state == JobState.failed and saved.lastDurationMs == 1234
    assert saved.lastStartedAt == NOW + timedelta(seconds=10) and saved.lastFinishedAt == NOW + timedelta(seconds=12)
    BackgroundJob.enqueue(JobKind.publish_catalog, 999, now=NOW + timedelta(seconds=13), preserve_retry=True, db_sess=db_session)
    assert saved.state == JobState.failed and saved.lastDurationMs == 1234


def test_worker_records_monotonic_execution_duration(db_session, worker_case, monkeypatch):
    import services.sales.worker as worker

    case = worker_case
    _start(case.payment)
    case.instant = NOW + timedelta(seconds=30)
    ticks = iter((100.0, 100.125))
    monkeypatch.setattr(worker, "perf_counter", lambda: next(ticks))
    assert case.run(max_jobs=1).processed == 1
    db_session.rollback()
    job = BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.reconcile_payment, referenceId=case.payment.order_id).one()
    assert job.lastDurationMs == 125 and job.lastStartedAt == job.lastFinishedAt == case.instant


def test_financial_results_require_explicit_interpretation(db_session, payment_case: PaymentCase):
    result = reconcile_order_payment(payment_case.order_id, gateway=payment_case.gateway)
    assert result.status == ReconcileStatus.not_started and result.reconciliation_done
    with pytest.raises(TypeError, match="explicitly"):
        bool(result)
    issue = issue_order(payment_case.order_id)
    assert issue.status == IssueStatus.not_ready and not issue.issued
    with pytest.raises(TypeError, match="explicitly"):
        bool(issue)
    assert issue_order(-1).status == IssueStatus.not_found
    assert reconcile_order_payment(-1, gateway=payment_case.gateway).status == ReconcileStatus.not_found


def _reviewed_payment(case: PaymentCase, session):
    merchant_id = _paid(case, session)
    case.gateway.status_error = "bank_invalid_response"
    assert reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2)).status == ReconcileStatus.manual_review
    case.gateway.status_error = None
    return merchant_id


def test_explicit_review_resolution_requires_new_verified_money_and_keeps_audit(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _reviewed_payment(case, db_session)
    paid_at = _order(db_session, case).paidAt
    result = resolve_payment_review(
        case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_reference="Bank check 456",
        gateway=case.gateway, now=NOW + timedelta(minutes=3),
    )
    assert result.status == ReconcileStatus.paid and result.fulfillment_state == "pending" and result.reason is None
    assert _order(db_session, case).paidAt == paid_at
    assert len(case.gateway.register_calls) == 1 and issue_order(case.order_id).issued
    db_session.rollback()
    rows = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.order_id).all()
    resolutions = [row for row in rows if any(change[0] == "source" and change[2] == "operator_bank_verification" for change in row.changes)]
    assert len(resolutions) == 1
    assert any(change[0] == "bankEvidenceRef" and change[2] == "Bank check 456" for change in resolutions[0].changes)


def test_old_unpaid_status_cannot_resolve_review_even_with_operator_request(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _reviewed_payment(case, db_session)
    case.gateway.set_observation(merchant_id, replace(
        case.gateway.observation(merchant_id), paid_amount_kopecks=0, state=GatewayState.pending,
    ))
    result = resolve_payment_review(
        case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_reference="Bank check 456",
        gateway=case.gateway, now=NOW + timedelta(minutes=3),
    )
    assert result.status == ReconcileStatus.manual_review and issue_order(case.order_id).status == IssueStatus.manual_review
    assert _attempt(db_session, case).paidAmountKopecks == case.total_kopecks


@pytest.mark.parametrize("fact", ["refund", "dispute"])
def test_review_resolution_cannot_erase_refund_or_dispute_history(db_session, payment_case: PaymentCase, fact: str):
    case = payment_case
    merchant_id = _paid(case, db_session)
    case.gateway.set_observation(merchant_id, replace(
        case.gateway.observation(merchant_id), refunded_amount_kopecks=100 if fact == "refund" else 0,
        disputed=fact == "dispute", state=GatewayState.unknown,
    ))
    reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=2))
    calls = len(case.gateway.status_calls)
    with pytest.raises(PublicError) as error:
        resolve_payment_review(
            case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_reference="Bank check 456",
            gateway=case.gateway, now=NOW + timedelta(minutes=3),
        )
    assert error.value.code == "review_not_resolvable" and len(case.gateway.status_calls) == calls
    attempt = _attempt(db_session, case)
    assert attempt.refundedAmountKopecks == (100 if fact == "refund" else 0) and attempt.disputed == (fact == "dispute")


def test_concurrent_observation_during_operator_lookup_prevents_clearing_review(db_session, payment_case: PaymentCase):
    case = payment_case
    merchant_id = _reviewed_payment(case, db_session)
    paid = case.gateway.observation(merchant_id)

    def concurrent_observation(_lookup):
        case.gateway.before_status = None
        case.gateway.set_observation(merchant_id, replace(paid, state=GatewayState.unknown))
        reconcile_order_payment(case.order_id, gateway=case.gateway, now=NOW + timedelta(minutes=3))
        case.gateway.set_observation(merchant_id, paid)

    case.gateway.before_status = concurrent_observation
    result = resolve_payment_review(
        case.order_id, merchant_order_id=merchant_id, operator="Developer", evidence_reference="Bank check 456",
        gateway=case.gateway, now=NOW + timedelta(minutes=3),
    )
    assert result.status == ReconcileStatus.manual_review
    assert _order(db_session, case).fulfillmentState == FulfillmentState.manual_review


def _commit_with_post_commit_failure(session, commit, phase: str, failure: Exception):
    accepted = False
    armed = True

    def mark_accepted(_session):
        nonlocal accepted
        accepted = True

    def fail(_session, *arguments):
        nonlocal armed
        if phase == "after_transaction_end" and (not accepted or arguments[0].parent is not None):
            return
        if armed:
            armed = False
            raise failure

    if phase == "after_transaction_end":
        sql_event.listen(session, "after_commit", mark_accepted)
    sql_event.listen(session, phase, fail)
    try:
        commit()
        raise AssertionError(f"Expected {phase} to fail after the actual commit")
    finally:
        sql_event.remove(session, phase, fail)
        if phase == "after_transaction_end":
            sql_event.remove(session, "after_commit", mark_accepted)


def _inject_post_commit_failure(monkeypatch, phase: str):
    real_factory = session_factory.create_session
    installed = False
    failure = OperationalError("AFTER COMMIT", None, RuntimeError(1213, "simulated callback failure"))

    def factory():
        nonlocal installed
        session = real_factory()
        if not installed:
            installed = True
            real_commit = session.commit

            def commit():
                _commit_with_post_commit_failure(session, real_commit, phase, failure)

            monkeypatch.setattr(session, "commit", commit)
        return session

    monkeypatch.setattr(session_factory, "create_session", factory)
    return failure


@pytest.mark.parametrize("phase", ["after_commit", "after_transaction_end"])
def test_post_commit_issuer_error_uses_stable_proof_without_second_issue(db_session, payment_case: PaymentCase, monkeypatch, phase: str):
    case = payment_case
    _paid(case, db_session)
    db_session.rollback()
    _inject_post_commit_failure(monkeypatch, phase)
    assert issue_order(case.order_id).status == IssueStatus.already_issued
    db_session.rollback()
    assert Ticket.query(db_sess=db_session).count() == 3
    assert Log.query(db_sess=db_session).filter_by(tableName=Ticket.__tablename__).count() == 3
    job = BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.deliver_order, referenceId=case.order_id).one()
    assert job.generation == 1


@pytest.mark.parametrize("phase", ["after_commit", "after_transaction_end"])
def test_post_commit_registration_error_reuses_original_bank_reply(db_session, payment_case: PaymentCase, monkeypatch, phase: str):
    case = payment_case
    failure = OperationalError("AFTER COMMIT", None, RuntimeError(1213, "simulated registration callback failure"))
    intercepted = _intercept_payment_commit(
        monkeypatch, "bankOrderId", lambda session, commit: _commit_with_post_commit_failure(session, commit, phase, failure),
    )
    result = _start(case)
    assert intercepted["injected"] and result["paymentUrl"] is not None
    assert len(case.gateway.register_calls) == 1 and not case.gateway.status_calls
    attempt = _attempt(db_session, case)
    assert result["paymentUrl"] == case.gateway.payment_url(attempt.bankOrderId)


@pytest.mark.parametrize("phase", ["after_commit", "after_transaction_end"])
def test_post_commit_observation_error_reuses_original_status_reply(db_session, payment_case: PaymentCase, monkeypatch, phase: str):
    case = payment_case
    _start(case)
    merchant_id = _attempt(db_session, case).merchantOrderId
    case.gateway.pay(merchant_id)
    failure = OperationalError("AFTER COMMIT", None, RuntimeError(1213, "simulated observation callback failure"))
    intercepted = _intercept_payment_commit(
        monkeypatch, "paidAmountKopecks", lambda session, commit: _commit_with_post_commit_failure(session, commit, phase, failure),
        predicate=lambda value: value > 0,
    )
    result = reconcile_order_payment(case.order_id, gateway=case.gateway)
    assert result.status == ReconcileStatus.paid and intercepted["injected"]
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 1
    assert _attempt(db_session, case).paidAmountKopecks == case.total_kopecks
    assert issue_order(case.order_id).issued
    db_session.rollback()
    assert Ticket.query(db_sess=db_session).count() == 3


@pytest.mark.parametrize("phase", ["after_commit", "after_transaction_end"])
def test_transaction_adapter_does_not_claim_second_job_after_post_commit_error(db_session, monkeypatch, phase: str):
    from services.sales.orders import retry_sales_transaction

    for reference in (987, 988):
        BackgroundJob.enqueue(JobKind.publish_catalog, reference, now=NOW, db_sess=db_session)
    db_session.commit()
    failure = _inject_post_commit_failure(monkeypatch, phase)
    calls = []

    def claim(session):
        calls.append(True)
        return BackgroundJob.claim(now=NOW, kinds=(JobKind.publish_catalog,), db_sess=session)

    with pytest.raises(OperationalError) as error:
        retry_sales_transaction(claim)
    assert error.value is failure and len(calls) == 1
    db_session.rollback()
    states = [job.state for job in BackgroundJob.query(db_sess=db_session).filter(BackgroundJob.referenceId.in_((987, 988))).all()]
    assert states.count(JobState.leased) == states.count(JobState.ready) == 1
