"""Cron and developer operations: python -m scripts.sales_worker --help."""

import argparse
import json
from dataclasses import asdict, replace
from datetime import datetime, timezone


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ticket sales worker; schema setup is a separate operation")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run one bounded cron batch")
    run.add_argument("--budget-seconds", type=float)
    run.add_argument("--max-jobs", type=int)
    jobs = commands.add_parser("list", help="Show durable failures and expired leases")
    jobs.add_argument("--all", action="store_true", dest="all_jobs")
    jobs.add_argument("--limit", type=int, default=50)
    retry = commands.add_parser("retry", help="Retry a job without changing payment facts")
    retry.add_argument("job_id", type=int)
    retry.add_argument("--operator", default="console", help="Operator name for the audit trail")
    commands.add_parser("sales", help="Список продаж, ключи витрины и версии каталогов")
    sale = commands.add_parser("sale", help="Настроить, открыть или приостановить продажу мероприятия")
    sale.add_argument("event_id", type=int)
    sale.add_argument("seller_id", type=int)
    sale.add_argument("state", nargs="?", choices=("configure", "open", "close"), default="configure")
    orders = commands.add_parser("orders", help="Search by ID/ref/email/ticket/bank ID, or list recent orders")
    orders.add_argument("query", nargs="?", type=str.strip)
    orders.add_argument("--attention", action="store_true")
    orders.add_argument("--limit", type=int, default=50)
    orders.add_argument("--offset", type=int, default=0)
    orders.add_argument("--group", choices=("all", "held", "paid", "undelivered"), default="all")
    order = commands.add_parser("order", help="Inspect order states and bank transaction IDs")
    order.add_argument("order_id", type=int)
    order.add_argument("--history", action="store_true")
    order.add_argument("--history-limit", type=int, default=50)
    reconcile = commands.add_parser("reconcile", help="Authenticate and check the original bank transaction")
    reconcile.add_argument("order_id", type=int)
    delivery = commands.add_parser("delivery", help="Retry delivery; explicit resend creates a new mail batch")
    delivery.add_argument("order_id", type=int)
    delivery.add_argument("--resend", action="store_true")
    delivery.add_argument("--operator", default="console", help="Operator name for the audit trail")
    close = commands.add_parser("close-unpaid", help="Release an expired hold only with proof of irrevocable closure from the bank")
    close.add_argument("order_id", type=int)
    close.add_argument("--merchant-order-id", required=True, help="Exact original merchant order number")
    close.add_argument("--operator", required=True)
    close.add_argument("--evidence", choices=("bank_closed", "registration_absent"), required=True)
    close.add_argument("--evidence-reference", required=True, help="Bank confirmation or support case reference; never a password/token")
    resolve = commands.add_parser("resolve-review", help="Resume a repairable review only after a fresh verified bank status")
    resolve.add_argument("order_id", type=int)
    resolve.add_argument("--merchant-order-id", required=True)
    resolve.add_argument("--operator", required=True)
    resolve.add_argument("--evidence-reference", required=True)
    manage = commands.add_parser("manage", help="Интерактивное управление продажами, заказами и очередью заданий")
    manage.add_argument("order_id", nargs="?", type=int, help="Номер заказа. Без номера открывается список для проверки.")
    manage.add_argument("--utc", action="store_true", help="Показывать время в UTC вместо московского")
    args = parser.parse_args(argv)
    if args.command in ("orders", "list") and not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")
    if args.command == "orders" and (not 0 <= args.offset <= 2**31 - 1 or args.query is not None and not 1 <= len(args.query) <= 254):
        parser.error("Invalid search text or offset")

    # Import after argument parsing: --help works without application secrets.
    # Production workers use the same configuration as WSGI, without HTTP routes.
    from bafser import PublicError

    from application import create_application
    from services.sales.admin import configure_sale, find_orders, inspect_order, list_jobs, list_sales, retry_job
    from services.sales.delivery import retry_order_delivery
    from services.sales.payments import confirm_unpaid_closure, get_sales_gateway, reconcile_order_payment, resolve_payment_review
    from services.sales.worker import WorkerConfig, run_worker

    app = create_application(register_routes=False)
    try:
        with app.app_context():
            if args.command == "run":
                started = datetime.now(timezone.utc).isoformat(timespec="seconds")
                config = app.config.get("SALES_WORKER_CONFIG", WorkerConfig())
                overrides: dict[str, int | float] = {}
                if args.budget_seconds is not None:
                    overrides["budget_seconds"] = args.budget_seconds
                if args.max_jobs is not None:
                    overrides["max_jobs"] = args.max_jobs
                result = {"startedAt": started, **asdict(run_worker(config=replace(config, **overrides)))}
            elif args.command == "manage":
                from bafser_config import stage_mode
                from scripts.sales_console import manage_order

                return manage_order(args.order_id, utc=args.utc, stage=stage_mode)
            elif args.command == "list":
                result = list_jobs(limit=args.limit, problem_only=not args.all_jobs)
            elif args.command == "orders":
                result = find_orders(args.query, attention_only=args.attention, limit=args.limit, offset=args.offset, group=args.group)
            elif args.command == "sales":
                result = list_sales()
            elif args.command == "sale":
                result = configure_sale(args.event_id, args.seller_id, args.state)
            elif args.command == "retry":
                result = {"queued": retry_job(args.job_id, operator=args.operator)}
            elif args.command == "order":
                result = inspect_order(args.order_id, history=args.history, history_limit=args.history_limit)
            elif args.command == "reconcile":
                result = asdict(reconcile_order_payment(args.order_id, gateway=get_sales_gateway()))
            elif args.command == "close-unpaid":
                result = asdict(
                    confirm_unpaid_closure(
                        args.order_id,
                        merchant_order_id=args.merchant_order_id,
                        operator=args.operator,
                        evidence_type=args.evidence,
                        evidence_reference=args.evidence_reference,
                    )
                )
            elif args.command == "resolve-review":
                result = asdict(
                    resolve_payment_review(
                        args.order_id,
                        merchant_order_id=args.merchant_order_id,
                        operator=args.operator,
                        evidence_reference=args.evidence_reference,
                        gateway=get_sales_gateway(),
                    )
                )
            else:
                result = {"queued": retry_order_delivery(args.order_id, resend_sent=args.resend, operator=args.operator)}
    except PublicError as error:
        print(json.dumps(error.get_dict(), ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    import sys

    arguments = sys.argv[1:]
    sys.argv[1:] = []
    raise SystemExit(main(arguments))
