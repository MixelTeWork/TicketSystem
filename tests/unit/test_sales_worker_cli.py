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


def _order_details() -> admin.OrderDetails:
    return {
        "id": 5, "orderRef": "a" * 32, "eventName": "Встреча", "buyerEmail": "buyer@example.org", "total": 100,
        "createdAt": "2026-12-17", "expiresAt": "2026-12-17", "paidAt": None, "issuedAt": None,
        "paymentState": "pending", "reservationState": "held", "fulfillmentState": "pending", "deliveryState": "pending",
        "attentionCode": None, "guidance": "", "actions": [], "items": [], "payments": [], "tickets": [], "deliveryParts": [], "jobs": [],
    }


@pytest.mark.parametrize("confirm,changed,expected", [("нет", False, 0), ("да", True, 2), ("да", False, 0)])
def test_review_refund_confirms_exact_ticket_selection(monkeypatch, capsys, confirm, changed, expected):
    from scripts import sales_console

    order: admin.OrderDetails = {
        **_order_details(), "paymentState": "paid", "reservationState": "consumed", "attentionCode": "payment_refunded",
        "buyerEmail": "buyer@example.test", "items": [{"id": 3, "position": 1, "typeName": "Вход", "finalPrice": 150, "discountAmount": 0}],
        "tickets": [{"id": 4, "code": "TEST", "orderItemId": 3, "deleted": True}], "payments": [{"refundedKopecks": 10000}],
        "fulfillmentState": "issued", "actions": ["review-refund"],
    }
    answers = iter(("Иван", confirm))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))
    monkeypatch.setattr(sales_console, "inspect_order", lambda _: {**order, "tickets": []} if changed else order)
    calls = []
    monkeypatch.setattr(sales_console, "review_refund", lambda identifier, **kw: calls.append((identifier, kw)) or True)
    assert sales_console._apply(order, "review-refund", "Подтвердить") == expected
    assert "Суммы не совпадают" in capsys.readouterr().out
    assert calls == ([(5, {"operator": "Иван", "amount": 10000, "deleted_ids": [4]})] if confirm == "да" and not changed else [])


@pytest.mark.parametrize("tty,term,no_color,enabled", [
    (True, "xterm-256color", None, True),
    (True, "dumb", None, False),
    (True, "xterm", "1", False),
    (False, "xterm", None, False),
])
def test_console_colors_only_interactive_output(monkeypatch, capsys, tty, term, no_color, enabled):
    from scripts import sales_console

    monkeypatch.setattr(sales_console.sys.stdout, "isatty", lambda: tty)
    monkeypatch.setenv("TERM", term)
    if no_color is None:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", no_color)
    sales_console._show_matches([
        {"id": 9, "createdAt": "2026-12-17", "paymentState": state, "total": 120, "attentionCode": None}
        for state in ("paid", "pending", "manual_review")
    ])
    output = capsys.readouterr().out
    for code, label in (("32", "подтверждена"), ("33", "ожидается"), ("1;31", "ручная проверка")):
        assert label in output
        assert (f"\033[{code}m{label}\033[0m" in output) == enabled
    assert ("\033[" in output) == enabled


@pytest.mark.parametrize("payment,reservation,fulfillment,delivery,tickets,mail", [
    ("closed", "released", "pending", "pending", None, None),
    ("pending", "held", "pending", "pending", None, None),
    ("paid", "held", "pending", "pending", "ожидают выпуска", None),
    ("paid", "consumed", "issued", "pending", "выпущены", "ожидает отправки"),
    ("paid", "consumed", "issued", "partial", "выпущены", "отправлены частично"),
    ("paid", "consumed", "issued", "sent", "выпущены", "отправлено"),
    ("manual_review", "held", "manual_review", "pending", "ручная проверка", None),
    ("paid", "consumed", "issued", "failed", "выпущены", "ошибка"),
])
def test_order_list_and_card_show_only_applicable_steps(monkeypatch, capsys, payment, reservation, fulfillment, delivery, tickets, mail):
    from scripts import sales_console

    monkeypatch.setattr(sales_console.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    order: admin.OrderDetails = {
        **_order_details(), "id": 21,
        "paymentState": payment, "reservationState": reservation, "fulfillmentState": fulfillment, "deliveryState": delivery,
    }
    sales_console._show_matches([order])
    summary = capsys.readouterr().out
    sales_console._show_order(order)
    card = capsys.readouterr().out
    if payment == "closed":
        assert "Встреча · бронь снята\n" in summary and "Бронь — снята\n" in card
        assert "\033[33m" not in summary + card
    for label, expected in (("Билеты", tickets), ("Письма" if delivery == "partial" else "Письмо", mail)):
        if expected is None:
            assert f" · {label.lower()} " not in summary and f"{label} — " not in card
        else:
            color = "32"
            if expected.startswith("ожида") or expected == "отправлены частично":
                color = "33"
            elif expected in ("ручная проверка", "ошибка"):
                color = "1;31"
            value = f"\033[{color}m{expected}\033[0m"
            assert f" · {label.lower()} {value}" in summary and f"{label} — {value}" in card


@pytest.mark.parametrize("stage", [False, True])
def test_sales_menu_explains_how_to_activate_configuration(monkeypatch, capsys, stage):
    from scripts import sales_console
    from services.sales.config import SalesConfig

    monkeypatch.setattr(sales_console.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sales_console, "find_orders", lambda *args, **kwargs: [])
    monkeypatch.setattr(sales_console, "get_sales_config", SalesConfig)
    monkeypatch.setattr(sales_console, "list_sales", lambda **kwargs: [])
    monkeypatch.setattr(sales_console, "list_sellers", lambda: [(3, "Организатор")])
    answers = iter(("П", "", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))
    assert sales_console.manage_order(None, stage=stage) == 0
    output = capsys.readouterr().out
    assert "TICKETSYSTEM_SALES_SELLER_ID" in output and "Организатор #3" in output
    assert ("~/ticketsystem/deploy.sh" in output) == (not stage)
    assert ("stage.env" in output and "publish" in output) == stage


@pytest.mark.parametrize("enabled,colors", [(True, True), (False, True), (True, False)])
def test_sales_menu_highlights_switches_and_catalog_lag(monkeypatch, capsys, tmp_path, enabled, colors):
    from scripts import sales_console
    from services.sales.config import SalesConfig

    config = SalesConfig(enabled=enabled, seller_id=3, public_origin="https://shop.test",
                         catalog_dir=tmp_path / "catalog", private_dir=tmp_path / "private")
    sale = {
        "id": 4, "eventId": 7, "eventName": "Фестиваль", "eventDate": "2027-01-15", "eventDeleted": False,
        "sellerId": 3, "sellerName": "Организатор", "saleKey": "a" * 32, "enabled": True, "catalogVersion": 2, "publishedVersion": 2,
    }
    entries = [
        sale, {**sale, "eventId": 8, "enabled": False}, {**sale, "eventId": 9, "id": None, "enabled": False},
        {**sale, "eventId": 10, "eventDeleted": True}, {**sale, "eventId": 11, "sellerId": 5},
        {**sale, "eventId": 12, "publishedVersion": 1},
    ]
    monkeypatch.setattr(sales_console.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("NO_COLOR", "" if colors else "1")
    monkeypatch.setattr(sales_console, "get_sales_config", lambda: config)
    monkeypatch.setattr(sales_console, "list_sales", lambda **kwargs: entries)
    monkeypatch.setattr(sales_console, "list_sellers", lambda: [(3, "Организатор")])
    monkeypatch.setattr(sales_console, "build_catalog", lambda *args, **kwargs: {"ticketTypes": []})
    answers = iter(("7", "", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))
    sales_console._sales_menu()
    output = capsys.readouterr().out
    assert "Фестиваль · выключена\n" in output and "Фестиваль · не подключена\n" in output
    assert "мероприятие удалено" in output and "продавец не совпадает" in output
    assert "каталог не обновлён" in output
    if not colors:
        assert "\033[" not in output
    else:
        code = "32" if enabled else "33"
        assert f"\033[{code}mвключена" in output and f"\033[{code}mпереключатель включён" in output
        assert "\033[33mвключена · мероприятие удалено" in output and "\033[33m · каталог не обновлён" in output
        assert ("приём заказов отключён" in output) == (not enabled)
        assert "\033[33mвключена · продавец недоступен" in sales_console._sale_status(sale, config, {})


def test_worker_summary_highlights_only_nonzero_counts(monkeypatch, capsys):
    from types import SimpleNamespace

    from scripts import sales_console

    monkeypatch.setattr(sales_console.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(builtins, "input", lambda prompt: "да")
    report = SimpleNamespace(busy=False, processed=0, completed=0, deferred=0, failed=0)
    monkeypatch.setattr(sales_console, "run_worker", lambda: report)
    sales_console._process_queue()
    assert "\033[" not in capsys.readouterr().out
    report.processed, report.completed, report.deferred, report.failed = 6, 3, 2, 1
    sales_console._process_queue()
    output = capsys.readouterr().out
    for code, text in (("32", "завершено 3"), ("33", "отложено 2"), ("1;31", "ошибок 1")):
        assert f"\033[{code}m{text}\033[0m" in output


def test_console_has_readable_labels_for_all_order_and_job_states(monkeypatch):
    from data.sales.delivery import DeliveryPartState
    from data.sales.jobs import JobState
    from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
    from scripts import sales_console

    monkeypatch.setenv("NO_COLOR", "1")
    for states in (DeliveryPartState, JobState, DeliveryState, FulfillmentState, PaymentState, ReservationState):
        for state in states:
            assert sales_console._state(state.value) != state.value


@pytest.mark.parametrize("command", [
    [], ["run"], ["list"], ["retry"], ["orders"], ["order"], ["reconcile"], ["delivery"], ["close-unpaid"], ["resolve-review"], ["manage"],
    ["sale"], ["sales"],
])
def test_help_exits_before_importing_application_or_reading_secrets(monkeypatch, capsys, command: list[str]):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name not in ("main", "application"), "CLI help must not import the configured application"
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


@pytest.mark.parametrize("confirm,changed", [("нет", False), ("да", False), ("да", True)])
def test_manage_requires_confirmation_and_records_the_operator_for_review(monkeypatch, capsys, confirm, changed):
    from types import SimpleNamespace

    from scripts import sales_console
    from services.sales.payments import ReconcileResult, ReconcileStatus

    case = {
        "id": 9, "total": 120, "paymentState": "manual_review", "reservationState": "held", "fulfillmentState": "pending",
        "deliveryState": "pending", "attentionCode": "payment_state_unverified", "guidance": "Сверьте платёж.",
        "payments": [{"merchantOrderId": "a" * 32, "bankOrderId": "original-bank-id"}], "actions": ["resolve-review"], "jobs": [],
    }
    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    updated = {**case, "payments": [{"merchantOrderId": "b" * 32, "bankOrderId": "new-bank-id"}]}
    snapshots = iter([case, updated if changed else case, updated])
    monkeypatch.setattr(sales_console, "inspect_order", lambda order: next(snapshots))
    monkeypatch.setattr(sales_console, "find_orders", lambda *args, **kwargs: [])
    monkeypatch.setattr(sales_console, "get_sales_gateway", lambda: "gateway")
    responses = iter(("1", "Оператор", "Сверка 14", confirm, "", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(responses))
    calls = []
    def resolve(order_id, **kwargs):
        calls.append((order_id, kwargs))
        return ReconcileResult(ReconcileStatus.paid)

    monkeypatch.setattr(sales_console, "resolve_payment_review", resolve)

    assert sales_console.manage_order(9) == 0
    expected = (9, {"merchant_order_id": "a" * 32, "operator": "Оператор", "evidence_reference": "Сверка 14", "gateway": "gateway"})
    assert calls == ([expected] if confirm == "да" and not changed else [])
    output = capsys.readouterr().out
    assert ("Данные заказа изменились" in output) == changed
    assert output.count("Заказ #00000009") == 2


@pytest.mark.parametrize("action", ["close-unpaid", "resend"])
def test_manage_rejects_stale_bank_status_and_completed_resend(monkeypatch, capsys, action):
    from scripts import sales_console

    payment = {"merchantOrderId": "a" * 32, "bankOrderId": "bank", "providerPaymentState": "CREATED", "paidKopecks": 0}
    order: admin.OrderDetails = {
        **_order_details(), "actions": [action], "payments": [payment], "deliveryParts": [{"batch": 1}],
    }
    if action == "close-unpaid":
        updated = {**order, "payments": [{**payment, "providerPaymentState": "APPROVED"}]}
        answers = iter(("А", "1", "Сверка 14", "да"))
    else:
        updated = {**order, "deliveryParts": [{"batch": 1}, {"batch": 2}]}
        answers = iter(("А", "да"))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))
    monkeypatch.setattr(sales_console, "inspect_order", lambda order: updated)
    monkeypatch.setattr(sales_console, "confirm_unpaid_closure", lambda *args, **kwargs: pytest.fail("stale bank status"))
    monkeypatch.setattr(sales_console, "retry_order_delivery", lambda *args, **kwargs: pytest.fail("stale delivery"))
    assert sales_console._apply(order, action, "Применить") == 2
    assert "Данные заказа изменились" in capsys.readouterr().out


@pytest.mark.parametrize("utc,times", [
    (False, ("18.12.2026 01:15:30", "18.12.2026 01:17:30")),
    (True, ("17.12.2026 22:15:30", "17.12.2026 22:17:30")),
])
def test_manage_browses_multiple_orders_and_history_without_restarting(monkeypatch, capsys, utc, times):
    from types import SimpleNamespace

    from scripts import sales_console

    def inspect(identifier, *, history=False, history_limit=50):
        order = {
            "id": identifier, "total": 120, "paymentState": "pending", "reservationState": "held", "fulfillmentState": "pending",
            "deliveryState": "pending", "attentionCode": None, "guidance": "", "payments": [], "actions": [], "jobs": [],
            "orderRef": "ref", "buyerEmail": "buyer@example.org", "deliveryParts": [],
            "items": [{"id": 8, "position": 1, "typeName": "Тест\x1b[2J", "finalPrice": 120, "discountAmount": 0}],
            "tickets": [{"orderItemId": 8, "code": "ABC", "deleted": False}],
        }
        if history:
            order["history"] = [{"date": "2026-12-17", "table": "orders", "recordId": identifier, "action": "update",
                                 "userName": None, "changes": [["operator", None, "Оператор"],
                                                                ["updatedDate", "2026-12-17T22:15:30", "2026-12-17T22:17:30"]]}]
        return order

    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "inspect_order", inspect)
    monkeypatch.setattr(sales_console, "find_orders", lambda query, **kwargs: [{"id": 8}] if query == "8" else [])
    answers = iter(("500", "С", "И", "З", "О", "", "8", "", ""))

    def terminal(prompt):
        answer = next(answers)
        print(prompt + answer)
        return answer

    monkeypatch.setattr(builtins, "input", terminal)

    assert sales_console.manage_order(9, utc=utc) == 0
    output = capsys.readouterr().out
    assert all(value in output for value in times)
    assert all(text in output for text in ("Такого действия нет", "билет ABC", "Оператор", "Заданий нет", "Заказ #00000008"))
    assert output.count("Заказ #00000009") == 2 and "\x1b" not in output
    assert "> С\n\n── Билеты и письма" in output and "> З\n\n── Задания заказа" in output
    history = output.split("> И\n\n", 1)[1].split("> З", 1)[0]
    assert "История заказа · #00000009" in history and "Заказ #00000009" not in history
    assert f"updatedDate  {times[0]} → {times[1]}" in history
    assert "\n\nС — состав и доставка" in history


def test_manage_spaces_commands_and_confirmation_without_color(monkeypatch, capsys):
    from scripts import sales_console

    monkeypatch.setattr(sales_console.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(builtins, "input", lambda prompt: print(prompt + " Да ") or " Да ")
    assert sales_console._confirm("Подтвердить")
    assert capsys.readouterr().out == "Подтвердить? Введите «да» >  Да \n\n"
    assert sales_console._history_change(["source", None, "bank_status"]) == 'source = "bank_status"'
    assert sales_console._history_change(["state", "pending", "paid"]) == 'state  "pending" → "paid"'
    assert "\x1b" not in sales_console._history_change(["operator", None, "\x1b[2J"])


def test_manage_retries_only_confirmed_failed_jobs_and_confirms_worker_run(monkeypatch, capsys):
    from types import SimpleNamespace

    from scripts import sales_console

    job = {"id": 7, "generation": 3, "kind": "issue_order", "state": "failed", "referenceId": 9, "errorCode": "issue_failed",
           "leaseUntil": None, "lastStartedAt": None, "attempts": 5}
    calls = []

    def jobs(*, problem_only, job_id=None):
        if job_id is not None:
            return [job if job_id == 7 else {**job, "id": 6, "state": "done"}]
        return [job] if problem_only else [job, {**job, "id": 6, "state": "done"}]

    def retry(identifier, *, operator, failed_generation):
        calls.append((identifier, operator, failed_generation))
        return True

    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "find_orders", lambda *args, **kwargs: [])
    monkeypatch.setattr(sales_console, "list_jobs", jobs)
    monkeypatch.setattr(sales_console, "retry_job", retry)
    monkeypatch.setattr(sales_console, "run_worker", lambda: calls.append("run") or SimpleNamespace(busy=True))
    answers = iter(("/", "*", "6", "7", "А", "нет", "7", "Б", "да", "", "+", "нет", "+", "да", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))

    assert sales_console.manage_order(None) == 0
    assert calls == [(7, "Б", 3), "run"]
    assert "Выберите задание" in capsys.readouterr().out


@pytest.mark.parametrize("utc,expected", [(False, "18.12.2026 01:15:30"), (True, "17.12.2026 22:15:30")])
def test_console_time_zone_is_scoped_to_the_session(monkeypatch, capsys, utc, expected):
    from types import SimpleNamespace

    from scripts import sales_console

    stamp = "2026-12-17T22:15:30Z"
    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "find_orders", lambda *args, **kwargs: [
        {"id": 9, "createdAt": stamp, "paymentState": "pending", "total": 120, "attentionCode": None},
    ])
    monkeypatch.setattr(builtins, "input", lambda prompt: "")
    assert sales_console.manage_order(None, utc=utc) == 0
    output = capsys.readouterr().out
    assert expected in output and ("в UTC" if utc else "по МСК") in output
    assert sales_console._time(stamp) == "18.12.2026 01:15:30"
    for field in ("createdDate", "merchIssuedAt"):
        assert "18.12.2026 01:15:30" in sales_console._history_change([field, None, stamp[:-1]])
    assert stamp in sales_console._history_change(["personName", None, stamp])


def test_choose_order_by_email_needs_a_number_among_matching_orders(monkeypatch, capsys):
    from scripts import sales_console

    orders = [{"id": number, "createdAt": "2026-12-16", "paymentState": "pending", "total": 100, "attentionCode": None} for number in (2, 17)]
    monkeypatch.setattr(sales_console, "find_orders", lambda query, **kwargs: orders if query == "buyer@example.org" else [])
    opened = []
    monkeypatch.setattr(sales_console, "_order_menu", opened.append)
    answers = iter(("buyer@example.org", "22", "#00000017", "2", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: next(answers))
    sales_console._browse_orders()
    assert opened == [17, 2]
    assert "Нет такого номера" in capsys.readouterr().out


def test_manage_pages_and_filters_without_exposing_email_or_terminal_escapes(monkeypatch, capsys):
    from types import SimpleNamespace

    from scripts import sales_console

    calls = []

    def find(query, **options):
        offset = options.get("offset", 0)
        calls.append((options.get("group", "all"), offset, query))
        order = {
            "createdAt": "2026-12-17T22:15:30Z", "total": 100, "paymentState": "pending", "attentionCode": None,
            "eventName": "Подпись\x1b[2J", "reservationState": "held", "fulfillmentState": "pending",
            "deliveryState": "pending", "buyerEmail": "hidden@example.test",
        }
        return [{**order, "id": index + 1} for index in range(offset, min(23, offset + options["limit"]))]

    monkeypatch.setattr(sales_console.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sales_console, "find_orders", find)
    opened, prompts = [], []
    monkeypatch.setattr(sales_console, "_order_menu", opened.append)
    answers = iter(("?", "Б", ">", ">", "<", "=", "Н", "О", "buyer@example.test", ">", "22", "+", "нет", ""))
    monkeypatch.setattr(builtins, "input", lambda prompt: prompts.append(prompt) or next(answers))
    assert sales_console.manage_order(None, stage=True) == 0
    assert calls[1:4] == [("held", 0, None), ("held", 20, None), ("held", 0, None)]
    assert calls[4:7] == [("paid", 0, None), ("undelivered", 0, None), ("undelivered", 0, None)]
    assert opened == [22] and calls[-3:] == [("all", 20, "buyer@example.test")] * 3
    assert any("[ТЕСТ]" in prompt and "Обработать очередь" in prompt for prompt in prompts)
    output = capsys.readouterr().out
    assert "ТЕСТОВАЯ СРЕДА" in output and "страница 2" in output and "#00000023" in output
    assert "hidden@example.test" not in output and "\x1b" not in output


def test_worker_cleanup_limit_matches_both_maintenance_consumers():
    from services.sales.worker import WorkerConfig

    assert WorkerConfig(cleanup_limit=10000).cleanup_limit == 10000
    with pytest.raises(ValueError, match="Invalid sales worker limits"):
        WorkerConfig(cleanup_limit=10001)


@pytest.mark.parametrize("arguments", [["paid", "5"], ["retry", "5", "--force-paid"]])
def test_cli_has_no_command_or_retry_option_to_declare_payment_paid(monkeypatch, arguments: list[str]):
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        assert name not in ("main", "application"), "Invalid commands must fail before opening the application"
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
    (["orders", " " + "a" * 254 + " "], ("orders", "a" * 254, False, 50), [{"id": 9}]),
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

    def find_orders(query, *, attention_only, limit, offset, group):
        assert entered["active"]
        assert offset == 0 and group == "all"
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

    runtime = ModuleType("application")

    def create_application(*, register_routes):
        assert not register_routes
        return Application()

    runtime.create_application = create_application
    monkeypatch.setitem(sys.modules, "application", runtime)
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
