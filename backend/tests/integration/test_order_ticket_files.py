from __future__ import annotations

import os
import re
from datetime import timedelta
from email.parser import BytesParser
from email.policy import SMTP
from pathlib import Path

import pytest

from data.sales.order import Order
from data.ticket import Ticket
from services.sales import orders, ticket_files
from test_order_delivery import (
    START,
    _complete,
    delivery_app_context as delivery_app_context,
    delivery_case as delivery_case,
    paid_order as paid_order,
    renderer as renderer,
    reserved_order as reserved_order,
    sales_context as sales_context,
)
from test_sales_commands import NOW

HEADERS = {"Authorization": "Bearer " + "a" * 64}


@pytest.fixture
def ticket_path(app, db_session, sales_context, delivery_case, monkeypatch):
    config = sales_context.config
    config.catalog_dir.mkdir(exist_ok=True)
    monkeypatch.setitem(app.config, "SALES_CONFIG", config)
    monkeypatch.setattr(orders, "get_datetime_utc", lambda: START)
    monkeypatch.setattr(ticket_files, "get_datetime_utc", lambda: START)
    order = Order.get(delivery_case.context.order_id, db_sess=db_session)
    path = f"/api/public/sales/v1/orders/{order.publicRef}"
    db_session.rollback()
    return path


def test_status_links_match_the_first_email_and_require_the_guest_secret(
    client, db_session, sales_context, delivery_case, ticket_path, renderer, monkeypatch,
):
    case = delivery_case
    assert "ticketFiles" not in client.get(ticket_path, headers=HEADERS).json
    assert not case.run().done and not case.mail.messages
    response = client.get(ticket_path, headers=HEADERS)
    assert response.status_code == 200 and response.cache_control.no_store and response.cache_control.private
    manifest = response.json["ticketFiles"]
    assert manifest["total"] == 3 and manifest["expiresAt"] == response.json["accessExpiresAt"]
    files = manifest["tickets"]
    assert [(t["position"], t["personName"], t["typeName"]) for t in files] == [
        (1, "Visitor 0", "Standard"), (2, "Visitor 1", "Premium"), (3, "Visitor 2", "Weekend"),
    ]
    assert len({t["file"] for t in files}) == 3 and all(re.fullmatch(r"[a-f0-9]{64}\.png", t["file"]) for t in files)
    assert client.get(ticket_path).status_code == 404
    assert client.get(ticket_path, headers={"Authorization": "Bearer " + "b" * 64}).status_code == 404
    assert client.get(ticket_path, headers={**HEADERS, "Origin": "https://other.example.test"}).status_code == 403
    assert _complete(case).done and len(case.mail.messages) == 1
    assert len(renderer.calls) == 3
    public = sales_context.config.catalog_dir / "tickets"
    pngs = [(public / t["file"]).read_bytes() for t in files]
    message = BytesParser(policy=SMTP).parsebytes(case.mail.messages[0])
    assert pngs == [part.get_payload(decode=True) for part in message.iter_attachments()]
    assert not list(public.glob("*.json")) and not list(public.glob("*.spool"))

    ticket = Ticket.query(db_sess=db_session).filter_by(orderItemId=case.context.item_ids[0]).one()
    ticket.personName = "Новое имя"
    ticket.deleted = True
    order = Order.get(case.context.order_id, db_sess=db_session)
    order.attentionCode = "payment_refunded"
    db_session.commit()
    assert client.get(ticket_path, headers=HEADERS).json["ticketFiles"] == manifest
    assert [(public / t["file"]).read_bytes() for t in files] == pngs

    deadline = NOW + timedelta(days=1)
    monkeypatch.setattr(ticket_files, "get_datetime_utc", lambda: deadline)
    assert "ticketFiles" not in client.get(ticket_path, headers=HEADERS).json
    monkeypatch.setattr(orders, "get_datetime_utc", lambda: deadline)
    assert client.get(ticket_path, headers=HEADERS).status_code == 404
    assert ticket_files.cleanup_ticket_files(sales_context.config, now=deadline - timedelta(seconds=1), limit=100) == (0, 0)
    assert len(list(public.glob("*.png"))) == 3
    assert ticket_files.cleanup_ticket_files(sales_context.config, now=deadline, limit=1) == (1, 1)
    assert len(list(public.glob("*.png"))) == 2
    assert ticket_files.cleanup_ticket_files(sales_context.config, now=deadline, limit=100) == (2, 0)
    assert not list(public.glob("*.png"))
    assert not list((sales_context.config.private_dir / "ticket-links").glob("*.json"))
    assert (public / "index.html").exists()


def test_publication_error_never_blocks_email(client, delivery_case, sales_context, ticket_path, monkeypatch):
    write = ticket_files._write
    public = sales_context.config.catalog_dir / "tickets"

    def fail(*args, **kwargs):
        if list(public.glob("*.png")):
            raise OSError("no space")
        write(*args, **kwargs)

    monkeypatch.setattr(ticket_files, "_write", fail)
    assert _complete(delivery_case).done and len(delivery_case.mail.messages) == 1
    assert "ticketFiles" not in client.get(ticket_path, headers=HEADERS).json
    assert len(list(public.glob("*.png"))) == 1
    ticket_files.cleanup_ticket_files(sales_context.config, now=NOW + timedelta(days=1), limit=100)
    assert not list(public.glob("*.png"))


def test_cleanup_rotates_and_ignores_unrelated_files(sales_context, ticket_path):
    config = sales_context.config
    folder = config.catalog_dir / "tickets"
    folder.mkdir()
    config.private_dir.mkdir(parents=True, exist_ok=True)
    fresh = folder / ("a" * 64 + ".png")
    stale = folder / ("b" * 64 + ".png")
    other = folder / "test.png"
    for path in (fresh, stale, other):
        deadline = NOW + timedelta(days=2 if path == fresh else 1)
        ticket_files._write(path, b"example", deadline, mode=0o644)
    ticket_files.cleanup_ticket_files(config, now=NOW + timedelta(days=1), limit=1)
    assert stale.exists()
    ticket_files.cleanup_ticket_files(config, now=NOW + timedelta(days=1), limit=1)
    assert set(folder.iterdir()) == {fresh, other}


@pytest.mark.skipif(os.name == "nt", reason="Symlink creation requires privileges on Windows")
def test_wrong_directory_never_publishes_or_deletes_files(client, sales_context, delivery_case, ticket_path, tmp_path: Path):
    config = sales_context.config
    target = tmp_path / "unrelated"
    target.mkdir(mode=0o700)
    original_mode = target.stat().st_mode
    data = target / ("c" * 64 + ".png")
    ticket_files._write(data, b"keep", NOW, mode=0o600)
    (config.catalog_dir / "tickets").symlink_to(target, target_is_directory=True)
    assert _complete(delivery_case).done and len(delivery_case.mail.messages) == 1
    assert "ticketFiles" not in client.get(ticket_path, headers=HEADERS).json
    ticket_files.cleanup_ticket_files(config, now=NOW + timedelta(days=1), limit=100)
    assert target.stat().st_mode == original_mode and list(target.iterdir()) == [data]
