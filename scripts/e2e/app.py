"""Compose the real entrypoint with network-only providers inside the disposable stand."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hmac
import json
import os
from pathlib import Path
import sys

if os.environ.get("E2E_TEST_ONLY") != "disposable-browser-stand" or os.environ.get("DBPATH") != (
    "e2e:e2e-only@mysql:3306/ticketsystem_e2e"
):
    raise RuntimeError("This launcher is restricted to the disposable E2E database")
if os.environ.get("TICKETSYSTEM_STORAGE_DIR") != "/state" or os.environ.get("TICKETSYSTEM_SALES_ENABLED") != "0":
    raise RuntimeError("Invalid isolated E2E storage or startup configuration")

# No production guard is bypassed: main starts with sales disabled, then this
# stand-only composition installs the real adapters pointing at isolated sockets.
from main import app
from bafser import RequestPolicy, request_policy
from flask import jsonify, request
from integrations.alfa import AlfaConfig, AlfaGateway, AlfaReceiptProfile
from integrations.mail import MailConfig, SMTPConfig, SMTPMailTransport
from services.sales.delivery import DeliveryConfig
from services.sales.spool import SpoolConfig
from services.sales.worker import WorkerConfig

app.config["SALES_CONFIG"] = replace(app.config["SALES_CONFIG"], enabled=True)
app.extensions["sales_gateway"] = AlfaGateway(AlfaConfig(
    api_base="https://alfa.rbsuat.com/payment/rest", user_name="r-e2e-api", password="e2e-bank-password",
    public_origin="https://shop.test",
    return_url="https://shop.test/tickets/result", fail_url="https://shop.test/tickets/result",
    payment_origins=("https://bank.test",), registration_enabled=True,
    receipt=AlfaReceiptProfile(tax_system=0, tax_type=0, payment_method=4, payment_object=4),
    expiration_timezone="UTC", timeout_seconds=3,
))
app.extensions["sales_mail_transport"] = SMTPMailTransport(SMTPConfig(
    host="mail.test", port=2465, username="e2e-smtp", password="e2e-password", security="ssl", timeout_seconds=3,
))
app.config["SALES_DELIVERY_CONFIG"] = DeliveryConfig(
    spool=SpoolConfig(Path("/state/spool")),
    mail=MailConfig(sender_email="tickets@example.test", support_email="support@example.test", max_message_bytes=90_000),
    retry_seconds=1, prepare_tickets_per_call=20,
)
app.config["SALES_WORKER_CONFIG"] = WorkerConfig(
    budget_seconds=3, max_jobs=100, lease_seconds=15, poll_seconds=1,
    retry_base_seconds=1, retry_max_seconds=3,
)


def parse_reservation_seconds(raw: bytes) -> int:
    """Only the two fixed diagnostic TTLs belong in this private test control."""
    if not 0 < len(raw) <= 128:
        raise ValueError("Invalid reservation control size")

    def only_seconds(pairs: list[tuple[str, object]]) -> dict[str, object]:
        # Inspect pairs so a repeated seconds key cannot silently replace the first.
        if len(pairs) != 1 or pairs[0][0] != "seconds":
            raise ValueError("Expected only seconds")
        return dict(pairs)

    data = json.loads(raw.decode("utf-8"), object_pairs_hook=only_seconds)
    if not isinstance(data, dict) or type(data.get("seconds")) is not int or data["seconds"] not in (5, 1200):
        raise ValueError("Invalid reservation duration")
    return data["seconds"]


@app.post("/__e2e/reservation-seconds")
@request_policy(RequestPolicy(max_content_length=128, authenticate=False, log_body=False, log_query=False, cache_control="no-store"))
def set_reservation_seconds():
    """Affects new reservations in this app process; stored order deadlines stay immutable."""
    token = os.environ.get("E2E_CONTROL_TOKEN", "")
    supplied = request.headers.get("X-E2E-Control", "")
    if (
        not token
        or request.scheme != "http"
        or request.host != "app:8000"
        or request.headers.get("Origin") is not None
        or not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))
    ):
        return jsonify(error="forbidden"), 403
    if (
        request.mimetype != "application/json"
        or request.headers.get("Transfer-Encoding") is not None
        or request.content_length is None
        or not 0 < request.content_length <= 128
    ):
        return jsonify(error="invalid_reservation_control"), 400
    try:
        raw = request.get_data(cache=False)
        if len(raw) != request.content_length:
            raise ValueError("Incomplete reservation control")
        seconds = parse_reservation_seconds(raw)
    except (ValueError, UnicodeError):
        return jsonify(error="invalid_reservation_control"), 400
    app.config["SALES_CONFIG"] = replace(app.config["SALES_CONFIG"], reservation_seconds=seconds)
    return jsonify(seconds=seconds)


def seed() -> None:
    """Only create synthetic rows in a fresh database; never reset an existing one."""
    from bafser import db_session
    from PIL import Image

    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale
    from data.ticket import Ticket
    from data.ticket_category import TicketCategory
    from data.ticket_type import TicketType
    from data.user import User
    from services.sales.catalog import publish_catalog

    with app.app_context(), db_session.create_session() as session:
        if session.query(Event).first() is not None:
            raise RuntimeError("E2E seeding requires a fresh database")
        admin = User.get_admin(db_sess=session)
        if admin is None:
            raise RuntimeError("Run explicit main.py --setup before seeding")
        admin.set_password("E2eAdmin2026!")
        organizer = User.new(admin, "e2e-organizer", "E2eOrganizer2026!", "Организатор E2E", [Roles.manager], db_sess=session, commit=False)
        clerk = User.new(admin, "e2e-clerk", "E2eClerk2026!", "Клерк E2E", [Roles.clerk], bossId=organizer.id, db_sess=session, commit=False)
        session.commit()
        event = Event.new(organizer, "Браузерное мероприятие E2E", (datetime.now(timezone.utc) + timedelta(days=30)).date(), twoDays=True)
        event = Event.get(event.id, for_update=True, db_sess=session)
        admin.add_access(event.id, organizer, commit=False)
        clerk.add_access(event.id, organizer, commit=False)
        sale = Sale.configure(admin, event, organizer)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        variants = []
        definitions = (
            ("Standard E2E", 100, 200, [0]),
            ("Premium E2E", 300, 200, [0, 1]),
            ("Последний E2E", 150, 1, [1]),
            ("Распродан E2E", 200, 1, [0]),
            ("Макет E2E", 100, None, [0]),
        )
        for index, (name, price, quantity, offsets) in enumerate(definitions):
            category = TicketCategory.add(organizer, event, name, now)
            variant = TicketType.add(organizer, event, name, price, now, category, offsets, quantity=quantity)
            variant.onlineSaleEnabled = index != 4
            variants.append(variant)
        sale.enabled = True
        PromoCode.add(organizer, event, "ЧАСТЬ-20", "percent", 20, 2, now + timedelta(days=10))
        PromoCode.add(organizer, event, "FIX-100", "fixed", 100, 100, None)
        Ticket.new(organizer, variants[3], event, "Тестовый занятый билет", "", "", "e2e-sold-ticket", 200)
        fixture = {
            "adminUrl": "https://admin.test", "shopUrl": "https://shop.test", "saleKey": sale.publicKey,
            "event": {"id": event.id, "name": event.name},
            "types": [{"id": row.id, "name": row.name, "price": row.price} for row in variants[:4]],
            "designType": {"id": variants[4].id, "name": variants[4].name, "price": variants[4].price},
            "users": {
                "admin": {"login": admin.login, "password": "E2eAdmin2026!"},
                "organizer": {"login": organizer.login, "password": "E2eOrganizer2026!"},
                "basic": {"login": clerk.login, "password": "E2eClerk2026!"},
            },
            "promos": {"partial": "ЧАСТЬ-20", "fixed": "FIX-100"},
            "fontPath": "/fixtures/PTSans-Regular.ttf", "backgroundPath": "/fixtures/background.png",
        }
        sale_id = sale.id
        session.commit()
        publish_catalog(sale_id)
        Path("/artifacts/fixture.json").write_text(json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8")
        Image.new("RGB", (800, 500), "#e9f4ff").save("/artifacts/background.png")


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        from werkzeug.serving import make_server

        make_server("0.0.0.0", 8000, app, threaded=True).serve_forever()
    elif sys.argv[1:] == ["seed"]:
        seed()
    elif sys.argv[1:] == ["worker"]:
        from services.sales.worker import run_worker

        with app.app_context():
            print(json.dumps(asdict(run_worker())))
    else:
        raise SystemExit("Use seed, serve or worker")
