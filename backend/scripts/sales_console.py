"""Interactive operations on one order, using the existing audited commands."""

import sys
from typing import Any

from services.sales.admin import find_orders, inspect_order, retry_job
from services.sales.delivery import retry_order_delivery
from services.sales.payments import (
    ReconcileResult,
    ReconcileStatus,
    confirm_unpaid_closure,
    get_sales_gateway,
    reconcile_order_payment,
    resolve_payment_review,
)

_LABELS = {
    "reconcile": "Сверить оплату с банком",
    "resolve-review": "Возобновить обработку после подтверждения оплаты",
    "close-unpaid": "Снять бронь по подтверждению банка",
    "delivery": "Повторить отправку недоставленных билетов",
    "resend": "Отправить комплект билетов ещё раз",
}

_STATES = {
    "not_started": "не начата",
    "registering": "регистрация в банке",
    "pending": "ожидается",
    "unknown": "уточняется",
    "paid": "подтверждена",
    "closed": "закрыта",
    "manual_review": "ручная проверка",
    "held": "удерживается",
    "released": "снята",
    "consumed": "использована",
    "issued": "выпущены",
    "partial": "частично отправлены",
    "sent": "отправлены",
    "failed": "ошибка",
}


def _show_order(order: dict[str, Any]) -> None:
    print(f"Заказ #{order['id']:08d} · {order['total']} ₽")
    for label, key in (
        ("Оплата", "paymentState"), ("Бронь", "reservationState"), ("Билеты", "fulfillmentState"), ("Письмо", "deliveryState"),
    ):
        state = order[key]
        print(f"{label} — {_STATES.get(state, state)}")
    for attempt in order["payments"]:
        print(f"Заказ у продавца — {attempt['merchantOrderId']}; транзакция — {attempt['bankOrderId'] or 'ещё нет'}")
    if order["attentionCode"]:
        print(f"Причина проверки — {order['attentionCode']}")
    print(order["guidance"])


def manage_order(order_id: int | None) -> int:
    if not sys.stdin.isatty():
        print("Откройте CLI в интерактивном терминале.", file=sys.stderr)
        return 2
    try:
        if order_id is None:
            orders = find_orders(None, attention_only=True, limit=20)
            for entry in orders:
                print(f"#{entry['id']:08d} · {entry['total']} ₽ · {entry['attentionCode'] or entry['paymentState']}")
            selected = input("Введите номер заказа или Enter для выхода: ").strip().removeprefix("#")
            if not selected:
                return 0
            if not selected.isascii() or not selected.isdecimal() or len(selected) > 10:
                print("Введите номер заказа цифрами.")
                return 2
            order_id = int(selected)
        order = inspect_order(order_id)
        if order is None:
            print("Заказ не найден.")
            return 2
        _show_order(order)
        actions = {action: _LABELS[action] for action in order["actions"]}
        for job in order["jobs"]:
            if job["state"] == "failed":
                actions[f"retry:{job['id']}"] = f"Повторить задание {job['id']} ({job['kind']})"
        if not actions:
            print("Доступных действий для заказа пока нет.")
            return 0
        choices = {str(number): action for number, action in enumerate(actions, 1)}
        for number, action in choices.items():
            print(f"{number}. {actions[action]}")
        choice = input("Выберите действие или Enter для выхода: ").strip()
        if not choice:
            return 0
        if choice not in choices:
            print("Такого действия нет в списке.")
            return 2
        action = choices[choice]
        outcome = _apply(order, action, actions[action])
        current = inspect_order(order_id)
        if current:
            _show_order(current)
        return outcome
    except (EOFError, KeyboardInterrupt):
        print("\nДействие прервано. Откройте заказ снова, чтобы увидеть его состояние.")
        return 130


def _show_bank_result(result: ReconcileResult, expected: ReconcileStatus | None = None) -> int:
    labels = {
        ReconcileStatus.paid: "Оплата подтверждена.",
        ReconcileStatus.closed: "Заказ закрыт без оплаты.",
        ReconcileStatus.pending: "Результат оплаты пока неизвестен.",
        ReconcileStatus.manual_review: "Заказ остаётся на ручной проверке.",
        ReconcileStatus.not_found: "Заказ не найден.",
        ReconcileStatus.not_started: "Оплата ещё не начата.",
    }
    print(labels[result.status])
    if result.reason:
        print(f"Причина — {result.reason}")
    return 2 if result.reason or expected is not None and result.status != expected else 0


def _apply(order: dict[str, Any], action: str, label: str) -> int:
    identifier = order["id"]
    operator = input("Имя оператора: ").strip() if action != "reconcile" else ""
    reference = ""
    evidence = ""
    if action in ("close-unpaid", "resolve-review"):
        if action == "close-unpaid":
            choices = {"1": "bank_closed"}
            print("1. Банк подтвердил, что заказ окончательно закрыт.")
            if not order["payments"][0]["bankOrderId"]:
                choices["2"] = "registration_absent"
                print("2. Банк подтвердил, что заказ не регистрировался.")
            evidence = choices.get(input("Выберите основание или Enter для отмены: ").strip(), "")
            if not evidence:
                print("Снятие брони отменено.")
                return 0
        reference = input("Номер подтверждения или обращения в банк: ").strip()
    if input(f"{label} для заказа #{identifier:08d}? Введите «да»: ").strip().casefold() != "да":
        print("Действие отменено.")
        return 0

    if action == "reconcile":
        return _show_bank_result(reconcile_order_payment(identifier, gateway=get_sales_gateway(), allow_registration=False))
    if action in ("close-unpaid", "resolve-review"):
        merchant = order["payments"][0]["merchantOrderId"]
        if action == "resolve-review":
            result = resolve_payment_review(
                identifier, merchant_order_id=merchant, operator=operator, evidence_reference=reference, gateway=get_sales_gateway(),
            )
            return _show_bank_result(result, ReconcileStatus.paid)
        result = confirm_unpaid_closure(
            identifier, merchant_order_id=merchant, operator=operator, evidence_type=evidence, evidence_reference=reference,
        )
        return _show_bank_result(result, ReconcileStatus.closed)
    if action.startswith("retry:"):
        queued = retry_job(int(action.removeprefix("retry:")), operator=operator)
        print("Задание добавлено в очередь." if queued else "Задание нельзя повторить в текущем состоянии.")
    else:
        queued = retry_order_delivery(identifier, resend_sent=action == "resend", operator=operator)
        print("Отправка добавлена в очередь." if queued else "Повторная отправка сейчас недоступна.")
    return 0 if queued else 2
