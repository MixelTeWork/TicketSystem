from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
import threading
from typing import TYPE_CHECKING
from uuid import uuid4

from bafser import PublicError
from factories import single_day_variant
import pytest
from sqlalchemy import select

from services.sales.orders import quote_cart, reserve_order
from services.sales.config import SalesConfig
from services.sales.contracts import CartJson, OrderIntent
from sales_inputs import make_cart, make_visitor

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

    from data.user import User
    from fixture_types import UserFactory


pytestmark = pytest.mark.mysql
NOW = datetime(2026, 11, 19, 12)


@pytest.fixture(autouse=True)
def require_mysql(app: Flask):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production MySQL current reads and concurrent reservations")


@dataclass(frozen=True)
class ConcurrentSale:
    event_id: int
    sale_key: str
    type_id: int
    config: SalesConfig


@pytest.fixture
def concurrent_sale(db_session: Session, admin: User, user_factory: UserFactory, tmp_path: Path) -> ConcurrentSale:
    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale

    seller = user_factory("concurrent-command-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Concurrent reservations", date(2026, 12, 1))
    Event.get(event.id, for_update=True, db_sess=db_session)
    sale = Sale.configure(admin, event, seller)
    variant = single_day_variant(admin, event, "Standard", 100, NOW, quantity=1)
    variant.onlineSaleEnabled = True
    sale.enabled = True
    PromoCode.add(admin, event, "LAST", "percent", 50, 1, NOW + timedelta(days=1))
    context = ConcurrentSale(event.id, sale.publicKey, variant.id, SalesConfig(
        enabled=True, seller_id=seller.id, public_origin="https://example.test",
        catalog_dir=tmp_path / "public", private_dir=tmp_path / "private",
    ))
    db_session.commit()
    return context


def _cart(context: ConcurrentSale, *, promo: str = "") -> CartJson:
    return make_cart("buyer@example.test", (make_visitor("visitor", context.type_id, "Visitor"),), promo)


def _intent(context: ConcurrentSale, *, promo: str = "") -> OrderIntent:
    cart = _cart(context, promo=promo)
    quote = quote_cart(context.sale_key, cart, config=context.config, now=NOW)
    return OrderIntent(cart, str(uuid4()), uuid4().hex + uuid4().hex, quote["quoteHash"])


def test_competing_last_place_reservations_have_one_winner(db_session: Session, concurrent_sale: ConcurrentSale):
    from data.sales.order import Order
    from data.sales.order import OrderItem

    context = concurrent_sale
    intents = (_intent(context), _intent(context))
    start = threading.Barrier(2)

    def reserve(intent: OrderIntent):
        start.wait(timeout=10)
        try:
            return reserve_order(context.sale_key, intent, config=context.config, now=NOW)
        except PublicError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, intents))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert results.count("insufficient_capacity") == 1
    assert Order.query(db_sess=db_session).count() == 1 and OrderItem.query(db_sess=db_session).count() == 1


def test_competing_last_promo_use_requires_new_quote_for_loser(db_session: Session, concurrent_sale: ConcurrentSale):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.ticket_type import TicketType

    context = concurrent_sale
    Event.get(context.event_id, for_update=True, db_sess=db_session)
    TicketType.get(context.type_id, for_update=True, db_sess=db_session).quantity = 2
    db_session.commit()
    intents = (_intent(context, promo="LAST"), _intent(context, promo="LAST"))
    start = threading.Barrier(2)

    def reserve(intent: OrderIntent):
        start.wait(timeout=10)
        try:
            return reserve_order(context.sale_key, intent, config=context.config, now=NOW)
        except PublicError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, intents))
    assert sum(isinstance(result, dict) for result in results) == 1
    errors = [result for result in results if isinstance(result, PublicError)]
    assert len(errors) == 1 and errors[0].code == "quote_changed"
    assert errors[0].details["quote"]["total"] == 100
    assert Order.query(db_sess=db_session).count() == 1
    assert OrderItem.query(db_sess=db_session).filter(OrderItem.discountAmount > 0).count() == 1


def test_concurrent_same_intention_returns_one_order(db_session: Session, concurrent_sale: ConcurrentSale):
    from data.sales.order import Order
    from data.sales.order import OrderItem

    context = concurrent_sale
    intent = _intent(context)
    start = threading.Barrier(2)

    def reserve():
        start.wait(timeout=10)
        return reserve_order(context.sale_key, intent, config=context.config, now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve)
        second = pool.submit(reserve)
        assert first.result(timeout=20) == second.result(timeout=20)
    assert Order.query(db_sess=db_session).count() == 1 and OrderItem.query(db_sess=db_session).count() == 1


@pytest.mark.parametrize("replay", [False, True])
def test_old_snapshot_cannot_hide_committed_hold_or_replay_positions(
    db_session: Session, concurrent_sale: ConcurrentSale, monkeypatch, replay: bool,
):
    from bafser import db_session as session_factory
    from data.sales.order import OrderItem

    context = concurrent_sale
    writer_intent = _intent(context)
    reader_intent = writer_intent if replay else _intent(context)
    real_factory = session_factory.create_session
    snapshot_ready, writer_done = threading.Event(), threading.Event()

    def old_snapshot_factory():
        session = real_factory()
        if threading.current_thread().name.startswith("old-snapshot"):
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            assert session.execute(select(OrderItem.id)).all() == []
            snapshot_ready.set()
            if not writer_done.wait(timeout=15):
                session.close()
                raise AssertionError("Writer did not commit while the reader retained its old snapshot")
        return session

    monkeypatch.setattr(session_factory, "create_session", old_snapshot_factory)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="old-snapshot") as pool:
        pending = pool.submit(reserve_order, context.sale_key, reader_intent, config=context.config, now=NOW)
        assert snapshot_ready.wait(timeout=10)
        try:
            created = reserve_order(context.sale_key, writer_intent, config=context.config, now=NOW)
        finally:
            writer_done.set()
        if replay:
            assert pending.result(timeout=15) == created
        else:
            with pytest.raises(PublicError) as error:
                pending.result(timeout=15)
            assert error.value.code == "insufficient_capacity"


def test_seller_who_scans_tickets_does_not_deadlock_public_capacity_reads(
    db_session: Session, admin: User, concurrent_sale: ConcurrentSale,
):
    from bafser import db_session as session_factory
    from sqlalchemy import event as sql_event
    from sqlalchemy.exc import OperationalError

    from data import Roles
    from services.sales.capacity import get_capacity_counts
    from data.event import Event
    from data.event_day import EventDay
    from services.sales.orders import _locked_sale, _require_open
    from data.ticket import Ticket
    from data.ticket_checkin import TicketCheckin
    from data.ticket_type import TicketType
    from data.user import User

    context = concurrent_sale
    event = Event.get(context.event_id, for_update=True, db_sess=db_session)
    variant = TicketType.get(context.type_id, for_update=True, db_sess=db_session)
    seller = User.get(context.config.seller_id, db_sess=db_session)
    seller.add_role(admin, Roles.usher, commit=False)
    seller.add_access(event.id, actor=admin, commit=False)
    ticket = Ticket.new(admin, variant, event, "Existing visitor", "", "", "", 100)
    ticket_id = ticket.id
    db_session.commit()
    reached = threading.Event()
    scanner_thread = threading.local()
    engine = db_session.get_bind()

    def before_sql(connection, cursor, statement, parameters, execution_context, executemany):
        if getattr(scanner_thread, "active", False) and statement.startswith("INSERT INTO `TicketCheckin`"):
            reached.set()

    sql_event.listen(engine, "before_cursor_execute", before_sql)
    try:
        with session_factory.create_session() as scan, session_factory.create_session() as public:
            item = Ticket.get(ticket_id, for_update=True, db_sess=scan)
            actor = User.get(context.config.seller_id, db_sess=scan)
            day = scan.query(EventDay).filter_by(eventId=context.event_id, dayOffset=0).one()
            sale, event = _locked_sale(public, context.sale_key)
            _require_open(sale, event, context.config)

            def checkin():
                scanner_thread.active = True
                try:
                    item.record_checkin(actor, day, now=NOW, commit=False)
                    scan.flush()
                    scan.commit()
                    return "committed"
                except OperationalError as error:
                    scan.rollback()
                    return error.orig.args[0]

            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(checkin)
                assert reached.wait(timeout=10)
                try:
                    counts = get_capacity_counts(event, [context.type_id])
                    assert counts[context.type_id].issued == 1
                finally:
                    public.rollback()
                assert pending.result(timeout=20) == "committed"
    finally:
        sql_event.remove(engine, "before_cursor_execute", before_sql)
    db_session.rollback()
    assert db_session.query(TicketCheckin).filter_by(ticketId=ticket_id, checkedById=context.config.seller_id).count() == 1
