from __future__ import annotations
from services.sales import admin

import builtins
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
from types import ModuleType

import pytest

from scripts.sales_worker import main


@pytest.mark.parametrize("command", [
    [], ["run"], ["list"], ["retry"], ["orders"], ["order"], ["reconcile"], ["delivery"], ["close-unpaid"], ["resolve-review"], ["manage"],
])
def test_help_exits_before_importing_application_or_reading_secrets(monkeypatch, capsys, command: list[str]):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name != "main", "CLI help must not import the configured application"
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    with pytest.raises(SystemExit) as stopped:
        main([*command, "--help"])
    assert stopped.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_python_module_help_works_with_no_application_environment():
    backend = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-m", "scripts.sales_worker", "--help"], cwd=backend,
        env={"PYTHONPATH": str(backend)}, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert all(command in result.stdout for command in ("run", "list", "retry", "order", "reconcile", "delivery"))
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("confirm", ["нет", "да"])
def test_manage_requires_confirmation_and_records_the_operator_for_review(monkeypatch, confirm):
    from types import SimpleNamespace

    from scripts import sales_console
    from services.sales.payments import ReconcileResult, ReconcileStatus

    case = {
        "id": 9, "total": 120, "paymentState": "manual_review", "reservationState": "held", "fulfillmentState": "pending",
        "deliveryState": "pending", "attentionCode": "payment_state_unverified", "guidance": "Сверьте платёж.",
        "payments": [{"merchantOrderId": "a" * 32, "bankOrderId": "original-bank-id"}], "actions": ["resolve-review"], "jobs": [],
    }
    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "inspect_order", lambda order: case)
    monkeypatch.setattr(sales_console, "get_sales_gateway", lambda: "gateway")
    responses = iter(("1", "Оператор", "Сверка 14", confirm))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(responses))
    calls = []
    def resolve(order_id, **kwargs):
        calls.append((order_id, kwargs))
        return ReconcileResult(ReconcileStatus.paid)

    monkeypatch.setattr(sales_console, "resolve_payment_review", resolve)

    assert sales_console.manage_order(9) == 0
    expected = (9, {"merchant_order_id": "a" * 32, "operator": "Оператор", "evidence_reference": "Сверка 14", "gateway": "gateway"})
    assert calls == ([expected] if confirm == "да" else [])


def test_worker_cleanup_limit_matches_both_maintenance_consumers():
    from services.sales.worker import WorkerConfig

    assert WorkerConfig(cleanup_limit=10000).cleanup_limit == 10000
    with pytest.raises(ValueError, match="Invalid sales worker limits"):
        WorkerConfig(cleanup_limit=10001)


@pytest.mark.parametrize("arguments", [["paid", "5"], ["retry", "5", "--force-paid"]])
def test_cli_has_no_command_or_retry_option_to_declare_payment_paid(monkeypatch, arguments: list[str]):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name != "main", "Invalid commands must fail before opening the application"
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    with pytest.raises(SystemExit) as stopped:
        main(arguments)
    assert stopped.value.code == 2


@pytest.mark.parametrize("arguments,expected_call,result", [
    (["run"], ("run", 5, 1, 9), {"processed": 2, "busy": False}),
    (["run", "--budget-seconds", "3"], ("run", 3, 1, 9), {"processed": 2, "busy": False}),
    (["run", "--max-jobs", "2"], ("run", 5, 2, 9), {"processed": 2, "busy": False}),
    (["run", "--budget-seconds", "12.5", "--max-jobs", "3"], ("run", 12.5, 3, 9), {"processed": 2, "busy": False}),
    (["list", "--all", "--limit", "7"], ("list", 7, False), [{"id": 7, "errorCode": "bank_timeout"}]),
    (["retry", "7"], ("retry", 7), {"queued": True}),
    (["orders", "buyer@example.test", "--attention", "--limit", "3"], ("orders", "buyer@example.test", True, 3), [{"id": 9}]),
    (["order", "9"], ("order", 9), {"id": 9, "paymentState": "unknown"}),
    (["reconcile", "9"], ("reconcile", 9), {
        "status": "pending", "payment_state": None, "reservation_state": None, "fulfillment_state": None, "reason": None,
    }),
    (["delivery", "9"], ("delivery", 9, False), {"queued": True}),
    (["delivery", "9", "--resend"], ("delivery", 9, True), {"queued": True}),
    (["close-unpaid", "9", "--merchant-order-id", "a" * 32, "--operator", "Developer",
      "--evidence", "registration_absent", "--evidence-reference", "Bank case 123"],
     ("close-unpaid", 9, "a" * 32, "Developer", "registration_absent", "Bank case 123"), {
         "status": "closed", "payment_state": None, "reservation_state": None, "fulfillment_state": None, "reason": None,
     }),
    (["resolve-review", "9", "--merchant-order-id", "a" * 32, "--operator", "Developer", "--evidence-reference", "Bank case 456"],
     ("resolve-review", 9, "a" * 32, "Developer", "Bank case 456"), {
         "status": "paid", "payment_state": None, "reservation_state": None, "fulfillment_state": None, "reason": None,
     }),
])
def test_cli_dispatches_inside_the_runtime_context_without_running_setup(
    monkeypatch, capsys, arguments: list[str], expected_call: tuple, result,
):
    from dataclasses import dataclass

    import services.sales.delivery as delivery
    import services.sales.payments as payments
    import services.sales.worker as worker
    from services.sales.worker import WorkerConfig
    import services.sales.payments as gateways

    calls = []
    entered = {"active": False}
    gateway = object()

    class Application:
        config = {"SALES_WORKER_CONFIG": WorkerConfig(budget_seconds=5, max_jobs=1, lease_seconds=20, max_attempts=9)}

        @contextmanager
        def app_context(self):
            assert not entered["active"]
            entered["active"] = True
            try:
                yield
            finally:
                entered["active"] = False

    @dataclass
    class Report:
        processed: int = 2
        busy: bool = False

    def run(*, config):
        assert entered["active"]
        calls.append(("run", config.budget_seconds, config.max_jobs, config.max_attempts))
        return Report()

    def list_jobs(*, limit, problem_only):
        assert entered["active"]
        calls.append(("list", limit, problem_only))
        return [{"id": 7, "errorCode": "bank_timeout"}]

    def retry_job(identifier, *, operator):
        assert entered["active"]
        assert operator == "console"
        calls.append(("retry", identifier))
        return True

    def find_orders(query, *, attention_only, limit):
        assert entered["active"]
        calls.append(("orders", query, attention_only, limit))
        return [{"id": 9}]

    def inspect_order(identifier, *, history, history_limit):
        assert entered["active"]
        assert history is False and history_limit == 50
        calls.append(("order", identifier))
        return {"id": identifier, "paymentState": "unknown"}

    def get_gateway():
        assert entered["active"]
        return gateway

    def reconcile_order_payment(identifier, *, gateway):
        assert entered["active"] and gateway is gateways.get_sales_gateway()
        calls.append(("reconcile", identifier))
        return payments.ReconcileResult(payments.ReconcileStatus.pending)

    def close_order(identifier, *, merchant_order_id, operator, evidence_type, evidence_reference):
        assert entered["active"]
        calls.append(("close-unpaid", identifier, merchant_order_id, operator, evidence_type, evidence_reference))
        return payments.ReconcileResult(payments.ReconcileStatus.closed)

    def resolve_review(identifier, *, merchant_order_id, operator, evidence_reference, gateway):
        assert entered["active"] and gateway is gateways.get_sales_gateway()
        calls.append(("resolve-review", identifier, merchant_order_id, operator, evidence_reference))
        return payments.ReconcileResult(payments.ReconcileStatus.paid)

    def retry_order_delivery(identifier, *, resend_sent, operator):
        assert entered["active"]
        assert operator == "console"
        calls.append(("delivery", identifier, resend_sent))
        return True

    runtime = ModuleType("main")
    runtime.app = Application()
    monkeypatch.setitem(sys.modules, "main", runtime)
    monkeypatch.setattr(worker, "run_worker", run)
    monkeypatch.setattr(admin, "list_jobs", list_jobs)
    monkeypatch.setattr(admin, "retry_job", retry_job)
    monkeypatch.setattr(admin, "find_orders", find_orders)
    monkeypatch.setattr(admin, "inspect_order", inspect_order)
    monkeypatch.setattr(gateways, "get_sales_gateway", get_gateway)
    monkeypatch.setattr(payments, "reconcile_order_payment", reconcile_order_payment)
    monkeypatch.setattr(payments, "confirm_unpaid_closure", close_order)
    monkeypatch.setattr(payments, "resolve_payment_review", resolve_review)
    monkeypatch.setattr(delivery, "retry_order_delivery", retry_order_delivery)
    capsys.readouterr()

    assert main(arguments) == 0
    assert calls == [expected_call] and not entered["active"]
    printed = json.loads(capsys.readouterr().out)
    if arguments[0] == "run":
        from datetime import datetime, timedelta

        assert datetime.fromisoformat(printed.pop("startedAt")).utcoffset() == timedelta(0)
    assert printed == result
