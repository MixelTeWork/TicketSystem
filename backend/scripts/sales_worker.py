"""Cron and developer operations: python -m scripts.sales_worker --help."""

import argparse
import json
from dataclasses import asdict, replace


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
    order = commands.add_parser("order", help="Inspect order states and bank transaction IDs")
    order.add_argument("order_id", type=int)
    reconcile = commands.add_parser("reconcile", help="Authenticate and check the original bank transaction")
    reconcile.add_argument("order_id", type=int)
    delivery = commands.add_parser("delivery", help="Retry delivery; explicit resend creates a new mail batch")
    delivery.add_argument("order_id", type=int)
    delivery.add_argument("--resend", action="store_true")
    args = parser.parse_args(argv)

    # Import after argument parsing: --help works without application secrets.
    # The production main config keeps AUTO_SETUP=False for ordinary imports.
    from data.order_delivery import retry_order_delivery
    from data.payment_commands import reconcile_order_payment
    from data.sales_worker import WorkerConfig, inspect_order, list_jobs, retry_job, run_worker
    from main import app
    from utils.sales_gateway import get_sales_gateway

    with app.app_context():
        if args.command == "run":
            config = app.config.get("SALES_WORKER_CONFIG", WorkerConfig())
            overrides: dict[str, int | float] = {}
            if args.budget_seconds is not None:
                overrides["budget_seconds"] = args.budget_seconds
            if args.max_jobs is not None:
                overrides["max_jobs"] = args.max_jobs
            result = asdict(run_worker(config=replace(config, **overrides)))
        elif args.command == "list":
            result = list_jobs(limit=args.limit, problem_only=not args.all_jobs)
        elif args.command == "retry":
            result = {"queued": retry_job(args.job_id)}
        elif args.command == "order":
            result = inspect_order(args.order_id)
        elif args.command == "reconcile":
            result = {"confirmed": reconcile_order_payment(args.order_id, gateway=get_sales_gateway())}
        else:
            result = {"queued": retry_order_delivery(args.order_id, resend_sent=args.resend)}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
