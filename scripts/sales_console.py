"""Interactive order and queue administration using the audited sales commands."""

import json
import os
import sys
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from bafser import PublicError
from data.sales.order import format_order_number
from services.sales.admin import JobEntry, OrderDetails, SaleEntry, configure_sale, find_orders, inspect_order
from services.sales.admin import list_jobs, list_sales, list_sellers, retry_job, review_refund
from services.sales.catalog import build_catalog
from services.sales.config import SalesConfig, get_sales_config
from services.sales.delivery import retry_order_delivery
from services.sales.payments import (
    ReconcileResult,
    ReconcileStatus,
    confirm_unpaid_closure,
    get_sales_gateway,
    reconcile_order_payment,
    resolve_payment_review,
)
from services.sales.worker import run_worker
from utils.dates import as_moscow

_utc = ContextVar("sales_console_utc", default=False)
_stage = ContextVar("sales_console_stage", default=False)

_LABELS = {
    "reconcile": "Сверить оплату с банком",
    "review-refund": "Подтвердить обработку возврата",
    "resolve-review": "Возобновить обработку после подтверждения оплаты",
    "close-unpaid": "Снять бронь по подтверждению банка",
    "delivery": "Повторить отправку недоставленных билетов",
    "resend": "Отправить комплект билетов ещё раз",
}

_TITLE = "1;36"
_SUCCESS = "32"
_WARNING = "33"
_ERROR = "1;31"
_PAGE_SIZE = 20
_VIEWS = {
    "!": ("Требуют внимания", "all"),
    "*": ("Последние заказы", "all"),
    "б": ("Удержанные брони", "held"),
    "=": ("Заказы с подтверждённой оплатой", "paid"),
    "н": ("Оплачены, отправка ещё не завершена", "undelivered"),
}

_AVAILABILITY = {
    "available": ("в продаже", _SUCCESS),
    "sold_out": ("распродано", _WARNING),
    "temporarily_reserved": ("все остатки в брони", _WARNING),
    "sales_closed": ("продажа закрыта", None),
}

_STATES = {
    "not_started": ("не начата", None),
    "registering": ("регистрация в банке", _WARNING),
    "pending": ("ожидается", _WARNING),
    "unknown": ("уточняется", _WARNING),
    "paid": ("подтверждена", _SUCCESS),
    "closed": ("закрыта", None),
    "manual_review": ("ручная проверка", _ERROR),
    "held": ("удерживается", _WARNING),
    "released": ("снята", None),
    "consumed": ("использована", _SUCCESS),
    "issued": ("выпущены", _SUCCESS),
    "partial": ("отправлены частично", _WARNING),
    "sending": ("отправляется", _WARNING),
    "sent": ("отправлено", _SUCCESS),
    "skipped": ("пропущено", _WARNING),
    "superseded": ("заменено", _WARNING),
    "failed": ("ошибка", _ERROR),
    "done": ("завершено", _SUCCESS),
    "leased": ("в работе", _WARNING),
    "ready": ("в очереди", _WARNING),
}

_JOBS = {
    "issue_order": "Выпуск билетов",
    "deliver_order": "Отправка письма",
    "reconcile_payment": "Сверка с банком",
    "expire_order": "Проверка срока брони",
    "publish_catalog": "Публикация каталога",
}


def _text(value: object) -> str:
    # Names, bank fields and audit comments are not trusted terminal input.
    return "".join(char if char.isprintable() else " " for char in str(value))


def _time(value: object) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        return _text(value)
    try:
        instant = datetime.fromisoformat(value[:-1])
    except ValueError:
        return _text(value)
    return (instant if _utc.get() else as_moscow(instant)).strftime("%d.%m.%Y %H:%M:%S")


def _color(text: str, code: str | None) -> str:
    if not code or not sys.stdout.isatty() or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return text
    return f"\033[{code}m{text}\033[0m"


def _heading(text: str) -> None:
    print(_color(f"── {text} ──", _TITLE))


def _shortcuts(*commands: tuple[str, str]) -> None:
    print(" · ".join(f"{_color(key, _TITLE)} — {label}" for key, label in commands))


def _ask(prompt: str) -> str:
    answer = input(f"{prompt} > ")
    print()
    return answer.strip()


def _state(value: str) -> str:
    label, color = _STATES.get(value, (value, None))
    return _color(_text(label), color)


def _order_progress(order: Mapping[str, object]) -> list[tuple[str, str]]:
    progress = [("Бронь", _state(str(order["reservationState"])))]
    paid = order["paymentState"] == "paid"
    fulfillment = str(order["fulfillmentState"])
    delivery = str(order["deliveryState"])
    # Pending is also the initial value for steps that have not been scheduled.
    if fulfillment != "pending":
        progress.append(("Билеты", _state(fulfillment)))
    elif paid:
        progress.append(("Билеты", _color("ожидают выпуска", _WARNING)))
    if delivery != "pending":
        progress.append(("Письма" if delivery == "partial" else "Письмо", _state(delivery)))
    elif paid and fulfillment == "issued":
        progress.append(("Письмо", _color("ожидает отправки", _WARNING)))
    return progress


def _show_queued(queued: bool) -> None:
    print(_color("Задание добавлено в очередь.", _SUCCESS) if queued else _color("Задание нельзя повторить в текущем состоянии.", _WARNING))


def _show_contents(order: OrderDetails) -> None:
    _heading(f"Билеты и письма · #{format_order_number(order['id'])}")
    print(_text(order["buyerEmail"]))
    tickets = {ticket["orderItemId"]: ticket for ticket in order["tickets"]}
    for item in order["items"]:
        ticket = tickets.get(item["id"])
        print(f"{item['position']}. {_text(item['typeName'])} · {item['finalPrice']} ₽"
              + (f" · скидка {item['discountAmount']} ₽ по коду {_text(item['promoCode'])}" if item["discountAmount"] else "")
              + (f" · билет {_text(ticket['code'])}" if ticket else " · билет не выпущен")
              + (_color(" (удалён)", _WARNING) if ticket and ticket["deleted"] else ""))
    if order["deliveryParts"]:
        print()
    for part in order["deliveryParts"]:
        print(f"Отправка {part['batch']} · письмо {part['number']}/{part['count']} · {_state(part['state'])} · попыток {part['attempts']}"
              + (f" · {_time(part['sentAt'])}" if part["sentAt"] else "")
              + (f" · {_color(_text(part['errorCode']), _ERROR)}" if part["errorCode"] else ""))


def _history_change(change: Any) -> str:
    if not isinstance(change, (list, tuple)) or len(change) != 3:
        return _text(json.dumps(change, ensure_ascii=False, default=str))
    field, old, new = change

    def value(item: Any) -> str:
        # Ticket dates in Log are UTC even when the ISO string has no suffix.
        if field in ("createdDate", "updatedDate", "merchIssuedAt") and isinstance(item, str):
            return _time(item.removesuffix("Z") + "Z")
        return _text(json.dumps(item, ensure_ascii=False, default=str))

    if old is None:
        return f"{_text(field)} = {value(new)}"
    return f"{_text(field)}  {value(old)} → {value(new)}"


def _show_history(order: OrderDetails) -> None:
    _heading(f"История заказа · #{format_order_number(order['id'])}")
    history = order.get("history", [])
    if not history:
        print("Записей пока нет.")
    for index, entry in enumerate(history):
        if index and index % 50 == 0 and _ask("Ещё 50 записей — + · Enter — назад") != "+":
            break
        stamp = _color(_time(entry["date"]), _TITLE)
        print(f"{stamp} · " + _text(f"{entry['table']} #{entry['recordId']} · {entry['action']} · {entry['userName'] or 'Система'}"))
        for change in entry["changes"] or []:
            print("  " + _history_change(change))


def _show_jobs(jobs: list[JobEntry]) -> None:
    if not jobs:
        print("Заданий нет.")
    for index, job in enumerate(jobs):
        if index:
            print()
        label = _JOBS.get(job["kind"], job["kind"])
        if "referenceId" in job:
            subject = "продажа" if job["kind"] == "publish_catalog" else "заказ"
            label += f" · {subject} #{job['referenceId']}"
        title = _color(f"Задание {job['id']}", _TITLE)
        print(f"{title} · {_text(label)} · {_state(job['state'])} · попыток {job['attempts']}")
        if job["errorCode"]:
            print("  Ошибка — " + _color(_text(job["errorCode"]), _ERROR))
        if job["state"] == "ready":
            print(f"  Запланировано на {_time(job['runAfter'])}")
        if job["leaseUntil"]:
            print(f"  Блокировка до {_time(job['leaseUntil'])}")
        if job["lastStartedAt"]:
            print(f"  Последний запуск {_time(job['lastStartedAt'])}"
                  + (f" · длительность {job['lastDurationMs']} мс" if job["lastDurationMs"] is not None else ""))


def _confirm(action: str) -> bool:
    prefix = _color("[ТЕСТ] ", _WARNING) if _stage.get() else ""
    return _ask(f"{prefix}{action}? Введите «да»").casefold() == "да"


def _queue() -> None:
    problems = True
    while True:
        _heading("Ошибки и просроченные блокировки" if problems else "Последние задания")
        jobs = list_jobs(problem_only=problems)
        _show_jobs(jobs)
        switch = "все" if problems else "проблемные"
        print()
        choice = _ask(f"Номер задания для просмотра и повтора · * — {switch} · Enter — назад")
        if not choice:
            return
        if choice == "*":
            problems = not problems
            continue
        if not choice.isascii() or not choice.isdecimal() or len(choice) > 10:
            print(_color("Введите номер задания.", _WARNING))
            continue
        selected = list_jobs(job_id=int(choice), problem_only=False)
        if not selected:
            print(_color("Задание не найдено.", _WARNING))
            continue
        _show_jobs(selected)
        job = selected[0]
        if job["state"] != "failed":
            print("Выберите задание со статусом «ошибка». Просроченные блокировки подхватит обработчик очереди.")
            continue
        operator = _ask("Имя оператора")
        if _confirm(f"Повторить задание {choice}"):
            queued = retry_job(int(choice), operator=operator, failed_generation=job["generation"])
            _show_queued(queued)


def _process_queue() -> None:
    if not _confirm("Обработать очередь, включая выпуск и отправку билетов"):
        return
    result = run_worker()
    if result.busy:
        print(_color("Очередь уже обрабатывается.", _WARNING))
    else:
        completed = _color(f"завершено {result.completed}", _SUCCESS if result.completed else None)
        deferred = _color(f"отложено {result.deferred}", _WARNING if result.deferred else None)
        failed = _color(f"ошибок {result.failed}", _ERROR if result.failed else None)
        print(f"Обработано {result.processed} · {completed} · {deferred} · {failed}")


def _show_order(order: OrderDetails) -> None:
    _heading(f"Заказ #{format_order_number(order['id'])} · {order['total']} ₽")
    if order.get("eventName"):
        print(f"{_text(order['eventName'])} · покупатель {_text(order['buyerEmail'])} · билетов в заказе {len(order['items'])}")
    if order.get("createdAt"):
        print(f"Создан {_time(order['createdAt'])} · срок оплаты до {_time(order['expiresAt'])}")
    for label, stamp in (("Оплачен", order.get("paidAt")), ("Билеты выпущены", order.get("issuedAt"))):
        if stamp:
            print(f"{label} {_time(stamp)}")
    print()
    print(f"Оплата — {_state(order['paymentState'])}")
    for label, state in _order_progress(order):
        print(f"{label} — {state}")
    for number, attempt in enumerate(order["payments"], 1):
        print()
        print(_color(f"Попытка {number}", _TITLE) + (f" · {_state(attempt['state'])}" if "state" in attempt else ""))
        print(f"  Заказ у продавца  {_text(attempt['merchantOrderId'])}")
        print(f"  Транзакция банка  {_text(attempt['bankOrderId'] or 'ещё нет')}")
        if attempt.get("providerOrderStatus") is not None:
            print(f"  Банк — {attempt['providerOrderStatus']} / {_text(attempt['providerPaymentState'])} · "
                  f"{attempt['providerActionCode']} — {_text(attempt['providerActionDescription'] or 'Нет расшифровки')}")
        if attempt.get("disputed"):
            print(_color("  Платёж оспорен", _ERROR))
        if attempt.get("errorCode"):
            print(_color(f"  Ошибка сверки — {_text(attempt['errorCode'])}", _ERROR))
        if "paidKopecks" in attempt:
            print(f"  Списано {_money(attempt['paidKopecks'])} · возвращено {_money(attempt['refundedKopecks'])}")
        if attempt.get("checkedAt"):
            print(f"  Последняя сверка {_time(attempt['checkedAt'])}")
    for job in order["jobs"]:
        if job["kind"] == "reconcile_payment" and job["state"] == "ready":
            print(f"Следующая сверка запланирована на {_time(job['runAfter'])}")
    if order["attentionCode"] or order["guidance"]:
        print()
    if order["attentionCode"] == "payment_refunded" and order["fulfillmentState"] == "issued":
        if "review-refund" in order["actions"]:
            print(_color("Банк подтвердил возврат. Проверьте сумму и возвращённые билеты.", _WARNING))
    elif order["attentionCode"]:
        print(_color(f"Причина проверки — {_text(order['attentionCode'])}", _ERROR))
    if order["guidance"]:
        print(_text(order["guidance"]))


def _money(kopecks: int) -> str:
    rubles, remainder = divmod(kopecks, 100)
    return f"{rubles}.{remainder:02d} ₽"


def _sale_title(sale: SaleEntry) -> str:
    return _text(f"#{sale['eventId']} · {sale['eventDate']} · {sale['eventName']}")


def _sale_status(sale: SaleEntry, config: SalesConfig, sellers: dict[int, str], *, detail: bool = False) -> str:
    if sale["id"] is None:
        return "не подключена"
    if not sale["enabled"]:
        return "переключатель выключен" if detail else "выключена"
    label = "переключатель включён" if detail else "включена"
    if sale["eventDeleted"]:
        return _color(f"{label} · мероприятие удалено", _WARNING)
    if sale["sellerId"] != config.seller_id:
        return _color(f"{label} · продавец не совпадает с настройками", _WARNING)
    if sale["sellerId"] not in sellers:
        return _color(f"{label} · продавец недоступен", _WARNING)
    if not config.enabled or not config.configured:
        return _color(f"{label} · приём заказов отключён", _WARNING)
    return _color(label, _SUCCESS)


def _show_sale(sale: SaleEntry, config: SalesConfig, sellers: dict[int, str]) -> None:
    print(_color(f"Мероприятие {_sale_title(sale)}", _TITLE))
    if sale["sellerId"] is not None:
        print(_text(f"Организатор #{sale['sellerId']} · {sale['sellerName'] or 'не найден'}"))
    if sale["eventDeleted"] and not sale["enabled"]:
        print(_color("Мероприятие удалено.", _WARNING))
    if config.seller_id is None:
        print(_color("В конфигурации не задан TICKETSYSTEM_SALES_SELLER_ID.", _WARNING))
    elif config.seller_id != sale["sellerId"] and not sale["enabled"]:
        print(_color("В конфигурации выбран другой продавец.", _WARNING))
    if sale["id"] is None:
        print("Продажа ещё не подключена. После подключения она останется закрытой.")
        return
    version, published = sale["catalogVersion"], sale["publishedVersion"]
    print(f"Продажа #{sale['id']} · {_sale_status(sale, config, sellers, detail=True)}")
    print(f"Витрина · eventId = {sale['eventId']} · saleKey = {_text(sale['saleKey'])}")
    print(_color(f"Каталог · опубликована версия {published} из {version}", _WARNING if published != version else None))
    catalog = build_catalog(sale["id"], config=config)
    if not catalog["ticketTypes"]:
        print("Нет видов для публикации. В админке укажите цену и отметьте «Разрешить онлайн-покупку».")
    for variant in catalog["ticketTypes"]:
        label, color = _AVAILABILITY[variant["status"]]
        print(f"  #{variant['typeId']} · {_text(variant['name'])} · {variant['price']} ₽ · {_color(label, color)}")


def _sale_action(sale: SaleEntry, config: SalesConfig) -> tuple[str, str] | None:
    if sale["enabled"]:
        return "close", "Приостановить продажу"
    if sale["eventDeleted"] or config.seller_id is None or config.seller_id != sale["sellerId"] or sale["sellerName"] is None:
        return None
    if sale["id"] is None:
        return "configure", "Подключить продажу"
    return "open", "Открыть продажу"


def _change_sale(sale: SaleEntry, operation: str, label: str) -> None:
    seller_id = sale["sellerId"]
    assert seller_id is not None
    if operation == "close":
        print("Новые заказы будут остановлены, существующие брони сохранятся.")
    if not _confirm(f"{label} · {_sale_title(sale)} · организатор #{seller_id}"):
        print("Действие отменено.")
        return
    try:
        configure_sale(sale["eventId"], seller_id, operation, expected=sale)
    except PublicError as error:
        print(_color(_text(error), _ERROR))
        return
    print(_color("Изменения сохранены.", _SUCCESS))


def _sales_menu() -> None:
    config = get_sales_config()
    selected = None
    while True:
        sales = {entry["eventId"]: entry for entry in list_sales(include_unconfigured=True)}
        sellers = dict(list_sellers())
        _heading("Продажи и каталоги")
        print(f"Сайт {_text(config.public_origin or 'не задан')} · продавец {config.seller_id or 'не задан'} · до {config.max_tickets} билетов")
        if not config.enabled:
            print(_color("Приём заказов отключён в конфигурации. Для запуска нужен TICKETSYSTEM_SALES_ENABLED=1.", _WARNING))
        sale = sales.get(selected) if selected is not None else None
        action = None
        if sale is None:
            if config.seller_id is None:
                print("Укажите ID продавца в TICKETSYSTEM_SALES_SELLER_ID.")
                if not sellers:
                    print("Нет подходящих продавцов. Добавьте организатора в админке.")
                for user_id, name in sellers.items():
                    print(f"  Организатор #{user_id} · {_text(name)}")
            if not config.enabled or config.seller_id is None:
                if _stage.get():
                    print("После изменения stage.env выйдите из меню, повторите publish и установку .htaccess.")
                else:
                    print("После изменения ~/ticketsystem/.env выйдите из меню и выполните bash ~/ticketsystem/deploy.sh.")
            if not sales:
                print("Нет мероприятий. Создайте мероприятие в админке.")
            if sales:
                print()
            for entry in sales.values():
                state = _sale_status(entry, config, sellers)
                if entry["eventDeleted"] and not entry["enabled"]:
                    state += " · мероприятие удалено"
                if entry["publishedVersion"] < entry["catalogVersion"]:
                    state += _color(" · каталог не обновлён", _WARNING)
                print(f"{_sale_title(entry)} · {state}")
            prompt = "Номер мероприятия"
        else:
            print()
            _show_sale(sale, config, sellers)
            action = _sale_action(sale, config)
            prompt = "Выберите действие"
        print()
        if action:
            print(_color(f"1. {action[1]}", _TITLE))
        choice = _ask(f"{prompt} · О — обновить · + — обработать очередь · Enter — назад").casefold()
        if not choice:
            if sale is None:
                return
            selected = None
        elif choice in ("о", "o"):
            continue
        elif choice == "+":
            _process_queue()
        elif sale is None:
            number = choice.removeprefix("#")
            if number.isascii() and number.isdecimal() and len(number) <= 10 and int(number) in sales:
                selected = int(number)
            else:
                print(_color("Введите номер мероприятия из списка.", _WARNING))
        elif choice == "1" and action:
            _change_sale(sale, *action)
        else:
            print(_color("Такого действия нет в списке.", _WARNING))


def _show_matches(orders: Sequence[Mapping[str, object]]) -> None:
    if not orders:
        print("Заказов в этом списке нет.")
    for index, entry in enumerate(orders):
        if index and entry.get("eventName"):
            print()
        state = str(entry["paymentState"])
        number = _color(f"#{format_order_number(int(str(entry['id'])))}", _TITLE)
        attention = entry["attentionCode"]
        if attention == "payment_refunded" and entry.get("fulfillmentState") == "issued":
            label = _color("возврат обработан", _SUCCESS) if entry.get("refundReviewed") else _color("возврат", _WARNING)
        else:
            label = _color(_text(attention), _ERROR) if attention else ""
        print(f"{number} · {_time(entry['createdAt'])} · {entry['total']} ₽ · {_state(state)}" + (f" · {label}" if label else ""))
        if entry.get("eventName"):
            progress = " · ".join(f"{label.lower()} {value}" for label, value in _order_progress(entry))
            print(f"  {_text(entry['eventName'])} · {progress}")


def _browse_orders() -> None:
    view, offset, search = "!", 0, None
    matches = []
    lookup = None
    reload = True
    more = False
    while True:
        if reload:
            if lookup is not None:
                matches = find_orders(lookup, limit=_PAGE_SIZE + 1)
                if len(matches) == 1:
                    lookup = None
                    _order_menu(int(str(matches[0]["id"])))
                    continue
                view, offset, search, lookup = "*", 0, lookup, None
            else:
                matches = find_orders(search, attention_only=view == "!", group=_VIEWS[view][1], limit=_PAGE_SIZE + 1, offset=offset)
            more = len(matches) > _PAGE_SIZE
            matches = matches[:_PAGE_SIZE]
            label = _VIEWS[view][0] if search is None else "Результаты поиска"
            _heading(f"{label} · страница {offset // _PAGE_SIZE + 1}")
            _show_matches(matches)
            if more or offset:
                print(" · ".join(label for label, available in (("< — назад", offset), ("> — дальше", more)) if available))
            reload = False
        print()
        _shortcuts(("*", "все"), ("!", "требуют внимания"), ("Б", "брони"), ("=", "оплаченные"), ("Н", "не отправлены"))
        _shortcuts(("П", "продажи и каталоги"), ("/", "задания"), ("+", "обработать очередь"), ("О", "обновить"))
        print("Поиск по номеру заказа, email, коду билета или ID платежа")
        query = _ask("Поиск или команда · ? — помощь · Enter — выход")
        if not query:
            return
        command = query.casefold()
        if command in _VIEWS:
            view, offset, search, reload = command, 0, None, True
            continue
        if command in ("о", "o", "<", ">"):
            if command == "<" and offset:
                offset -= _PAGE_SIZE
            elif command == ">" and more:
                offset += _PAGE_SIZE
            elif command in ("<", ">"):
                print("В этом направлении больше нет заказов.")
                continue
            reload = True
            continue
        if command in ("п", "s"):
            _sales_menu()
            reload = True
            continue
        if command == "?":
            _heading("Поиск и управление заказами")
            print("Введите номер заказа (17 или #00000017), полный email, код билета, UUID заказа, номер у продавца или ID банка.")
            print("Б — все удержанные брони, включая просроченные. Н — оплаченные заказы до завершения отправки.")
            print("В списках = и Н есть и заказы с последующим возвратом. Перед отправкой сверьте операции в карточке.")
            print("П — выберите мероприятие, чтобы подключить, открыть или приостановить продажу и получить ключ витрины.")
            print("Откройте заказ по номеру для сверки и повтора. Ожидание выпуска и доставки видно по мере обработки.")
            print("Время создания и срок оплаты показаны в часовом поясе текущего сеанса. Для UTC запустите manage --utc.")
            continue
        if query == "/":
            _queue()
            reload = True
            continue
        if query == "+":
            _process_queue()
            reload = True
            continue
        if len(query) > 254:
            print(_color("Слишком длинный запрос.", _WARNING))
            continue
        number = query.removeprefix("#")
        if number.isascii() and number.isdecimal() and len(number) <= 10:
            if any(row["id"] == int(number) for row in matches):
                _order_menu(int(number))
                reload = True
                continue
            if search is not None and matches:
                print(_color("Нет такого номера в списке. Введите * для поиска по всем заказам.", _WARNING))
                continue
        lookup, reload = query, True


def _actions(order: OrderDetails) -> dict[str, str]:
    actions = {action: _LABELS[action] for action in order["actions"]}
    for job in order["jobs"]:
        if job["state"] == "failed":
            actions[f"retry:{job['id']}"] = f"Повторить задание {job['id']} ({_text(_JOBS.get(job['kind'], job['kind']))})"
    return actions


def _order_menu(order_id: int) -> None:
    while True:
        order = inspect_order(order_id)
        if order is None:
            print(_color("Заказ не найден.", _WARNING))
            return
        _show_order(order)
        while True:
            print()
            actions = _actions(order)
            choices = {str(number): action for number, action in enumerate(actions, 1)}
            for number, action in choices.items():
                print(f"{_color(number, _TITLE)}. {actions[action]}")
            _shortcuts(("С", "состав и доставка"), ("И", "история"), ("З", "задания"), ("О", "обновить"))
            choice = _ask("Выберите действие · Enter — к поиску").casefold()
            if not choice:
                return
            if choice in ("с", "c"):
                _show_contents(order)
            elif choice in ("и", "i"):
                order = inspect_order(order_id, history=True, history_limit=1000)
                if order is None:
                    print(_color("Заказ не найден.", _WARNING))
                    return
                _show_history(order)
            elif choice in ("з", "j"):
                _heading(f"Задания заказа · #{format_order_number(order_id)}")
                _show_jobs(order["jobs"])
            elif choice in ("о", "o"):
                break
            elif choice in choices:
                action = choices[choice]
                try:
                    _apply(order, action, actions[action])
                except PublicError as error:
                    print(_color(_text(error), _ERROR))
                break
            else:
                print(_color("Такого действия нет в списке.", _WARNING))


def manage_order(order_id: int | None, *, utc: bool = False, stage: bool = False) -> int:
    if not sys.stdin.isatty():
        print("Откройте CLI в интерактивном терминале.", file=sys.stderr)
        return 2
    zone = "в UTC" if utc else "по МСК (для UTC добавьте --utc)"
    environment = _color("ТЕСТОВАЯ СРЕДА", _WARNING) if stage else "TicketSystem"
    print(f"{environment} · Продажи и заказы")
    print(f"Время указано {zone}.")
    print()
    token = _utc.set(utc)
    stage_token = _stage.set(stage)
    try:
        while True:
            try:
                if order_id is not None:
                    _order_menu(order_id)
                _browse_orders()
                return 0
            except PublicError as error:
                print(_color(_text(error), _ERROR))
            order_id = None
    except (EOFError, KeyboardInterrupt):
        print("\nДействие прервано. Откройте заказ снова, чтобы увидеть его состояние.")
        return 130
    finally:
        _utc.reset(token)
        _stage.reset(stage_token)


def _show_bank_result(result: ReconcileResult, expected: ReconcileStatus | None = None) -> int:
    labels = {
        ReconcileStatus.paid: "Оплата подтверждена.",
        ReconcileStatus.refunded: "Возврат подтверждён банком. Проверьте состав возвращённых билетов.",
        ReconcileStatus.closed: "Заказ закрыт без оплаты.",
        ReconcileStatus.pending: "Результат оплаты пока неизвестен.",
        ReconcileStatus.manual_review: "Заказ остаётся на ручной проверке.",
        ReconcileStatus.not_found: "Заказ не найден.",
        ReconcileStatus.not_started: "Оплата ещё не начата.",
    }
    color = _SUCCESS if result.status == ReconcileStatus.paid else _WARNING
    if result.reason or result.status in (ReconcileStatus.manual_review, ReconcileStatus.not_found):
        color = _ERROR
    print(_color(labels[result.status], color))
    if result.reason:
        print(_color(f"Причина — {_text(result.reason)}", _ERROR))
    return 2 if result.reason or expected is not None and result.status != expected else 0


def _confirmation_target(order: OrderDetails, action: str) -> tuple:
    # Periodic polling changes checkedAt without changing the operation being confirmed.
    attempts = [{key: value for key, value in item.items() if key != "checkedAt"} for item in order["payments"]]
    target = (order["paymentState"], order["reservationState"], order["attentionCode"], attempts)
    if action == "review-refund":
        return (*target, order["tickets"])
    if action in ("delivery", "resend"):
        return (*target, order["buyerEmail"], order["tickets"], order["deliveryParts"])
    if action.startswith("retry:"):
        return (*target, next(job for job in order["jobs"] if f"retry:{job['id']}" == action))
    return target


def _show_refund(order: OrderDetails) -> tuple[int, list[int]]:
    _show_contents(order)
    amount = order["payments"][-1]["refundedKopecks"]
    deleted = [ticket for ticket in order["tickets"] if ticket["deleted"]]
    prices = {item["id"]: item["finalPrice"] for item in order["items"]}
    removed = sum(prices[ticket["orderItemId"]] for ticket in deleted) * 100
    print(f"Всего возвращено {_money(amount)} · удалено билетов на {_money(removed)}")
    if removed != amount:
        print(_color("Суммы не совпадают. Проверьте, какие билеты удалены.", _WARNING))
    print("Подтверждение сохраняет отметку о проверке. Билеты и деньги останутся без изменений.")
    return amount, [ticket["id"] for ticket in deleted]


def _apply(order: OrderDetails, action: str, label: str) -> int:
    identifier = order["id"]
    refund = _show_refund(order) if action == "review-refund" else None
    operator = _ask("Имя оператора") if action != "reconcile" else ""
    reference = ""
    evidence = ""
    if action in ("close-unpaid", "resolve-review"):
        if len(order["payments"]) > 1:
            target = order["payments"][-1]
            print(f"Действие относится к последней попытке. Транзакция {_text(target['bankOrderId'] or 'ещё не назначена')}.")
            if _ask("Введите номер заказа у продавца из подтверждения банка") != target["merchantOrderId"]:
                print(_color("Номер не совпадает. Действие отменено.", _WARNING))
                return 2
        if action == "close-unpaid":
            choices = {"1": "bank_closed"}
            print("1. Банк подтвердил, что заказ окончательно закрыт.")
            if not order["payments"][-1]["bankOrderId"]:
                choices["2"] = "registration_absent"
                print("2. Банк подтвердил, что заказ не регистрировался.")
            evidence = choices.get(_ask("Выберите основание или Enter для отмены"), "")
            if not evidence:
                print("Снятие брони отменено.")
                return 0
        reference = _ask("Номер подтверждения или обращения в банк")
    if not _confirm(f"{label} для заказа #{format_order_number(identifier)}"):
        print("Действие отменено.")
        return 0

    current = inspect_order(identifier)
    if current is None or action not in _actions(current) or _confirmation_target(order, action) != _confirmation_target(current, action):
        print(_color("Данные заказа изменились. Проверьте обновлённую карточку.", _WARNING))
        return 2

    if action == "reconcile":
        return _show_bank_result(reconcile_order_payment(identifier, gateway=get_sales_gateway(), allow_registration=False))
    if refund is not None:
        amount, deleted_ids = refund
        if not review_refund(identifier, operator=operator, amount=amount, deleted_ids=deleted_ids):
            print(_color("Данные возврата изменились. Проверьте заказ ещё раз.", _WARNING))
            return 2
        print(_color("Обработка возврата подтверждена.", _SUCCESS))
        return 0
    if action in ("close-unpaid", "resolve-review"):
        merchant = order["payments"][-1]["merchantOrderId"]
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
        job = next(job for job in order["jobs"] if f"retry:{job['id']}" == action)
        queued = retry_job(job["id"], operator=operator, failed_generation=job["generation"])
        _show_queued(queued)
    else:
        queued = retry_order_delivery(identifier, resend_sent=action == "resend", operator=operator)
        print(_color("Отправка добавлена в очередь.", _SUCCESS) if queued else _color("Повторная отправка сейчас недоступна.", _WARNING))
    return 0 if queued else 2
