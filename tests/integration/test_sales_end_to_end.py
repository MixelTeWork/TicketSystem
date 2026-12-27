"""Guest HTTP purchases through the real worker, PNG renderer and MIME builder."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.parser import BytesParser
from email.policy import SMTP
from io import BytesIO
import json
from threading import Barrier
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from bafser import Log, db_session as session_factory
from fake_bank import FakeGateway
import pytest
from test_order_delivery import FakeMail
from test_sales_commands import NOW, SalesContext
from test_sales_commands import sales_context as sales_context

from services.sales.capacity import CapacityCounts, get_capacity_counts
from data.sales.delivery import DeliveryPart, DeliveryPartState
from data.event import Event
from data.sales.order import Order
from services.sales.delivery import DeliveryConfig
from data.sales.order import OrderItem
from data.sales.payment import PaymentAttempt
from services.sales.contracts import QuoteData
from data.sales.states import DeliveryState, FulfillmentState, PaymentState, ReservationState
from services.sales.worker import WorkerConfig, run_worker
from data.ticket import Ticket
from integrations.mail import MailConfig
from utils.ticket_rendering import RenderLimits
from services.sales.spool import SpoolConfig

if TYPE_CHECKING:
    from flask import Flask
    from flask.testing import FlaskClient


PREFIX = "/api/public/sales/v1"
BUYER_EMAIL = "buyer@example.test"
SUPPORT_EMAIL = "support@example.test"
MIME_LIMIT = 90_000


class VisitorPayload(TypedDict):
    clientItemId: str
    typeId: int
    personName: str
    personLink: str


class CartPayload(TypedDict):
    buyerEmail: str
    items: list[VisitorPayload]
    promoCode: str


class OrderPayload(CartPayload):
    requestId: str
    accessToken: str
    quoteHash: str


@dataclass(frozen=True)
class PreparedOrder:
    payload: OrderPayload = field(repr=False)
    quote: QuoteData


@dataclass(frozen=True)
class GuestOrder:
    order_id: int
    reference: str
    merchant_id: str
    bank_id: str
    payment_request_id: str
    prepared: PreparedOrder = field(repr=False)
    headers: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class IssuanceFacts:
    paid_at: datetime
    issued_at: datetime
    attempt_id: int
    ticket_ids: tuple[int, ...]
    ticket_codes: tuple[str, ...]
    ticket_history_ids: tuple[int, ...]


@dataclass
class SalesFlowCase:
    context: SalesContext
    delivery: DeliveryConfig
    gateway: FakeGateway
    mail: FakeMail
    instant: datetime = NOW


@pytest.fixture
def sales_flow_case(
    app: Flask, sales_context: SalesContext, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SalesFlowCase]:
    import data.sales.jobs as jobs
    import services.sales.delivery as delivery
    import services.sales.orders as fulfillment
    import services.sales.payments as payments
    import services.sales.catalog as catalogs
    import services.sales.orders as sales
    import services.sales.worker as worker
    import services.sales.catalog as recovery
    import services.sales.http as rates

    limits = RenderLimits()
    config = DeliveryConfig(
        SpoolConfig(sales_context.config.private_dir, max_png_bytes=limits.max_png_bytes),
        # This fits a real ticket PNG while forcing a twenty-ticket MIME split.
        MailConfig("tickets@example.test", SUPPORT_EMAIL, max_message_bytes=MIME_LIMIT), limits,
    )
    case = SalesFlowCase(sales_context, config, FakeGateway(), FakeMail())
    for module in (jobs, delivery, fulfillment, payments, catalogs, sales, worker, recovery, rates):
        monkeypatch.setattr(module, "get_datetime_utc", lambda: case.instant)
    monkeypatch.setitem(app.config, "SALES_CONFIG", sales_context.config)
    monkeypatch.setitem(app.config, "SALES_DELIVERY_CONFIG", config)
    monkeypatch.setitem(app.extensions, "sales_gateway", case.gateway)
    monkeypatch.setitem(app.extensions, "sales_mail_transport", case.mail)
    with app.app_context():
        yield case


def _prepare_order(
    client: FlaskClient, case: SalesFlowCase, type_ids: tuple[int, ...], *, promo_code: str = "",
    visitor_start: int = 0,
) -> PreparedOrder:
    cart: CartPayload = {
        "buyerEmail": BUYER_EMAIL,
        "promoCode": promo_code,
        "items": [
            {
                "clientItemId": f"visitor-{index}", "typeId": type_id,
                "personName": f"Посетитель Ёжик {index}", "personLink": f"https://example.test/{index}",
            }
            for index, type_id in enumerate(type_ids, start=visitor_start)
        ],
    }
    response = client.post(
        f"{PREFIX}/{case.context.sale_key}/quotes", json=cart,
        headers={"Origin": case.context.config.public_origin},
    )
    assert response.status_code == 200, response.json
    quote: QuoteData = response.json
    payload: OrderPayload = {
        **cart, "requestId": str(uuid4()), "accessToken": uuid4().hex + uuid4().hex, "quoteHash": quote["quoteHash"],
    }
    return PreparedOrder(payload, quote)


def _reserve_and_start(client: FlaskClient, case: SalesFlowCase, prepared: PreparedOrder) -> GuestOrder:
    headers = {"Origin": case.context.config.public_origin}
    url = f"{PREFIX}/{case.context.sale_key}/orders"
    reserved = client.post(url, json=prepared.payload, headers=headers)
    assert reserved.status_code == 201, reserved.json
    assert {key: reserved.json[key] for key in prepared.quote} == prepared.quote
    replay = client.post(url, json=prepared.payload, headers=headers)
    assert replay.status_code == 200 and replay.json == reserved.json

    reference = reserved.json["orderRef"]
    headers["Authorization"] = "Bearer " + prepared.payload["accessToken"]
    request_id = str(uuid4())
    payment_url = f"{PREFIX}/orders/{reference}/payment"
    started = client.post(payment_url, json={"requestId": request_id}, headers=headers)
    assert started.status_code == 200 and started.json["paymentUrl"], started.json
    replay = client.post(payment_url, json={"requestId": request_id}, headers=headers)
    assert replay.status_code == 202 and replay.json == {**started.json, "paymentUrl": None}
    with session_factory.create_session() as session:
        order = Order.query(db_sess=session).filter_by(publicRef=reference).one()
        attempt = PaymentAttempt.query(db_sess=session).filter_by(orderId=order.id).one()
        assert attempt.bankOrderId is not None
        assert attempt.state == PaymentState.pending and order.paidAt is None and order.issuedAt is None
        return GuestOrder(order.id, reference, attempt.merchantOrderId, attempt.bankOrderId, request_id, prepared, headers)


def _notify_paid(client: FlaskClient, case: SalesFlowCase, order: GuestOrder) -> None:
    case.gateway.pay(order.merchant_id)
    response = client.get(f"{PREFIX}/payment-notifications", query_string={"mdOrder": order.bank_id})
    assert response.status_code == 200


def _run_until_sent(case: SalesFlowCase, orders: tuple[GuestOrder, ...]) -> None:
    # Simulate once-a-minute cron without sleeping or weakening worker limits.
    for _ in range(40):
        case.instant += timedelta(minutes=1)
        report = run_worker(config=WorkerConfig())
        assert not report.busy and report.failed == report.lost_leases == 0, report
        with session_factory.create_session() as session:
            sent = Order.query(db_sess=session).filter(
                Order.id.in_([order.order_id for order in orders]), Order.deliveryState == DeliveryState.sent,
            ).count()
            if sent == len(orders):
                return
    pytest.fail("Orders did not finish within forty simulated cron invocations")


def _assert_public_status(client: FlaskClient, order: GuestOrder) -> None:
    response = client.get(f"{PREFIX}/orders/{order.reference}", headers=order.headers)
    assert response.status_code == 200, response.json
    assert response.json["total"] == order.prepared.quote["total"]
    assert response.json["currency"] == "RUB" and response.json["attentionCode"] is None
    assert tuple(response.json[key] for key in (
        "reservationState", "paymentState", "fulfillmentState", "deliveryState",
    )) == ("consumed", "paid", "issued", "sent")


def _issuance_facts(case: SalesFlowCase, guest: GuestOrder) -> IssuanceFacts:
    with session_factory.create_session() as session:
        order = Order.get(guest.order_id, db_sess=session)
        assert order is not None and order.requestId == guest.prepared.payload["requestId"]
        assert order.paymentState == PaymentState.paid and order.reservationState == ReservationState.consumed
        assert order.fulfillmentState == FulfillmentState.issued and order.attentionCode is None
        assert order.paidAt is not None and order.issuedAt is not None
        assert NOW <= order.paidAt <= order.issuedAt <= case.instant
        assert order.total == guest.prepared.quote["total"] and order.buyerEmail == BUYER_EMAIL
        attempt = PaymentAttempt.query(db_sess=session).filter_by(orderId=order.id).one()
        assert attempt.number == 1 and attempt.startRequestId == guest.payment_request_id
        assert attempt.merchantOrderId == guest.merchant_id and attempt.bankOrderId == guest.bank_id
        assert attempt.state == PaymentState.paid and attempt.activeSlot is None
        assert attempt.expectedAmountKopecks == attempt.paidAmountKopecks == order.total * 100
        assert attempt.refundedAmountKopecks == 0 and attempt.currency == "RUB"

        items = OrderItem.query(db_sess=session).filter_by(orderId=order.id).order_by(OrderItem.position).all()
        assert len(items) == len(guest.prepared.payload["items"])
        tickets = Ticket.query(includeDeleted=True, db_sess=session).filter(
            Ticket.orderItemId.in_([item.id for item in items]),
        ).order_by(Ticket.id).all()
        assert len(tickets) == len({ticket.code for ticket in tickets}) == len(items)
        by_item = {ticket.orderItemId: ticket for ticket in tickets}
        assert set(by_item) == {item.id for item in items}
        quoted = {item["clientItemId"]: item for item in guest.prepared.quote["items"]}
        for position, (item, visitor) in enumerate(zip(items, guest.prepared.payload["items"]), start=1):
            price = quoted[visitor["clientItemId"]]
            assert item.position == position and item.clientItemId == visitor["clientItemId"]
            assert item.typeId == visitor["typeId"] and item.personName == visitor["personName"]
            assert item.personLink == visitor["personLink"]
            assert (item.basePrice, item.discountAmount, item.finalPrice) == (
                price["basePrice"], price["discountAmount"], price["finalPrice"],
            )
            ticket = by_item[item.id]
            assert ticket.eventId == case.context.event_id and ticket.typeId == item.typeId
            assert ticket.price == item.finalPrice and ticket.promocode == (item.promoCode or "")
            assert ticket.personName == item.personName and ticket.personLink == item.personLink
            assert not ticket.deleted and ticket.createdById is None and ticket.createdDate == order.issuedAt
        assert sum(item.finalPrice for item in items) == sum(ticket.price for ticket in tickets) == order.total
        history = Log.query(db_sess=session).filter(
            Log.tableName == Ticket.__tablename__, Log.recordId.in_([ticket.id for ticket in tickets]),
        ).order_by(Log.id).all()
        assert Counter(row.recordId for row in history) == Counter(ticket.id for ticket in tickets)
        assert all(row.actionCode == "added" and row.userId is None and row.userName == "System" for row in history)
        return IssuanceFacts(
            order.paidAt, order.issuedAt, attempt.id, tuple(ticket.id for ticket in tickets),
            tuple(ticket.code for ticket in tickets), tuple(row.id for row in history),
        )


def _assert_mail_history(case: SalesFlowCase, orders: tuple[GuestOrder, ...]) -> Counter[str]:
    from PIL import Image

    with session_factory.create_session() as session:
        parts = DeliveryPart.query(db_sess=session).filter(
            DeliveryPart.orderId.in_([order.order_id for order in orders]),
        ).order_by(DeliveryPart.orderId, DeliveryPart.partNumber).all()
        assert parts and all(part.state == DeliveryPartState.sent for part in parts)
        by_message = {part.messageId: part for part in parts}
        assert len(by_message) == len(parts)
        by_order = {order.order_id: order for order in orders}
        ticket_positions = dict(
            session.query(Ticket.id, OrderItem.position).join(OrderItem, Ticket.orderItemId == OrderItem.id)
            .filter(OrderItem.orderId.in_(by_order)).all()
        )
        order_sizes = Counter(
            item.orderId for item in OrderItem.query(db_sess=session).filter(OrderItem.orderId.in_(by_order)).all()
        )
        counts: Counter[str] = Counter()
        assert case.mail.recipients == [BUYER_EMAIL] * len(case.mail.messages)
        for raw in case.mail.messages:
            assert len(raw) <= case.delivery.mail.max_message_bytes
            message = BytesParser(policy=SMTP).parsebytes(raw)
            assert not message.defects and message["To"] == BUYER_EMAIL
            assert message["Reply-To"] == case.delivery.mail.sender_email
            message_id = str(message["Message-ID"])
            part = by_message[message_id]
            counts[message_id] += 1
            guest = by_order[part.orderId]
            number = f"#{guest.order_id:08d}"
            suffix = f", письмо {part.partNumber} из {part.partCount}" if part.partCount > 1 else ""
            assert str(message["Subject"]) == f"Билеты к заказу {number}{suffix}"
            body = message.get_body(preferencelist=("plain",))
            assert body is not None and SUPPORT_EMAIL in body.get_content()
            assert number in body.get_content() and guest.reference not in body.get_content()
            attachments = list(message.iter_attachments())
            assert [attachment.get_filename() for attachment in attachments] == [
                "Билет.png" if order_sizes[part.orderId] == 1 else f"Билет {ticket_positions[identifier]}.png"
                for identifier in part.ticketIds
            ]
            for attachment in attachments:
                assert attachment.get_content_type() == "image/png"
                png = attachment.get_payload(decode=True)
                assert isinstance(png, bytes)
                with Image.open(BytesIO(png)) as image:
                    assert image.format == "PNG" and image.size == (1200, 700)
                    image.verify()

        assert set(counts) == set(by_message)
        for guest in orders:
            history = [part for part in parts if part.orderId == guest.order_id]
            assert [part.partNumber for part in history] == list(range(1, len(history) + 1))
            assert all(part.partCount == len(history) and part.batchNumber == 1 and part.source == "initial" for part in history)
            item_ids = [item.id for item in OrderItem.query(db_sess=session).filter_by(orderId=guest.order_id).all()]
            ticket_ids = [ticket.id for ticket in Ticket.query(db_sess=session).filter(Ticket.orderItemId.in_(item_ids)).all()]
            assert sorted(identifier for part in history for identifier in part.sentTicketIds) == sorted(ticket_ids)
            for part in history:
                assert part.sentTicketIds == part.ticketIds and part.attempts == counts[part.messageId]
                assert part.sentAt is not None and part.completedAt == part.sentAt
                assert NOW <= part.createdAt <= part.sentAt <= case.instant
        assert list((case.delivery.spool.private_dir / "ticket-spool").glob("*.spool")) == []
        return counts


def _capacity(case: SalesFlowCase) -> dict[int, CapacityCounts]:
    with session_factory.create_session() as session:
        event = Event.get(case.context.event_id, db_sess=session)
        assert event is not None
        return get_capacity_counts(event, case.context.type_ids, current=False)


def test_twenty_guest_tickets_use_real_png_split_mime_and_one_issue(
    client: FlaskClient, sales_flow_case: SalesFlowCase,
):
    case = sales_flow_case
    prepared = _prepare_order(client, case, tuple(case.context.type_ids[index % 3] for index in range(20)), promo_code="друг-20")
    assert prepared.quote["total"] == 5600 and prepared.quote["discountedCount"] == 2
    guest = _reserve_and_start(client, case, prepared)
    _notify_paid(client, case, guest)
    _run_until_sent(case, (guest,))

    _assert_public_status(client, guest)
    issued = _issuance_facts(case, guest)
    messages = _assert_mail_history(case, (guest,))
    assert len(issued.ticket_ids) == 20 and len(messages) > 1 and set(messages.values()) == {1}
    assert _capacity(case) == dict(zip(case.context.type_ids, (
        CapacityCounts(7, 0, 13), CapacityCounts(7, 0, 13), CapacityCounts(6, 0, None),
    )))
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 1

    # A repeated notification and later cron runs must preserve the same issue.
    before = case.mail.messages.copy()
    _notify_paid(client, case, guest)
    _run_until_sent(case, (guest,))
    assert _issuance_facts(case, guest) == issued and case.mail.messages == before


def test_unknown_smtp_acceptance_repeats_the_message_without_reissuing_tickets(
    client: FlaskClient, sales_flow_case: SalesFlowCase,
):
    case = sales_flow_case
    guest = _reserve_and_start(client, case, _prepare_order(client, case, case.context.type_ids, promo_code="ДРУГ-20"))
    case.mail.failures.append("mail_unknown")
    issued_before_send: list[IssuanceFacts] = []
    case.mail.before_send = lambda: issued_before_send.append(_issuance_facts(case, guest))
    _notify_paid(client, case, guest)
    _run_until_sent(case, (guest,))

    counts = _assert_mail_history(case, (guest,))
    assert list(counts.values()).count(2) == 1 and all(count in (1, 2) for count in counts.values())
    assert case.mail.messages[0] == case.mail.messages[1]
    assert len(issued_before_send) == len(case.mail.messages)
    assert all(facts == issued_before_send[0] for facts in issued_before_send)
    assert _issuance_facts(case, guest) == issued_before_send[0]
    assert len(issued_before_send[0].ticket_ids) == 3
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 1
    _assert_public_status(client, guest)


@pytest.mark.mysql
def test_ten_concurrent_guest_orders_fulfill_once_and_publish_sold_out(
    app: Flask, sales_flow_case: SalesFlowCase,
):
    if app.config["TEST_DB_KIND"] != "mysql":
        pytest.skip("requires production-compatible MySQL current reads and locking")
    from data.ticket_type import TicketType

    case = sales_flow_case
    type_id = case.context.type_ids[0]
    with session_factory.create_session() as session:
        Event.get(case.context.event_id, for_update=True, db_sess=session)
        variant = TicketType.get(type_id, for_update=True, db_sess=session)
        assert variant is not None
        variant.quantity = 10
        session.commit()
    with app.test_client() as client:
        prepared = tuple(_prepare_order(client, case, (type_id,), visitor_start=index) for index in range(11))
    barrier = Barrier(10)

    def buy(intent: PreparedOrder) -> GuestOrder:
        with app.test_client() as client:
            barrier.wait(timeout=20)
            return _reserve_and_start(client, case, intent)

    with ThreadPoolExecutor(max_workers=10) as executor:
        guests = tuple(executor.map(buy, prepared[:10]))
    assert len({guest.order_id for guest in guests}) == len({guest.bank_id for guest in guests}) == 10
    assert _capacity(case)[type_id] == CapacityCounts(0, 10, 0)
    with app.test_client() as client:
        response = client.post(
            f"{PREFIX}/{case.context.sale_key}/orders", json=prepared[-1].payload,
            headers={"Origin": case.context.config.public_origin},
        )
        assert response.status_code == 409 and response.json["code"] == "insufficient_capacity"
    with session_factory.create_session() as session:
        assert Order.query(db_sess=session).count() == PaymentAttempt.query(db_sess=session).count() == 10
        assert Ticket.query(db_sess=session).count() == 0
    for guest in guests:
        case.gateway.pay(guest.merchant_id)
    _run_until_sent(case, guests)

    with app.test_client() as client:
        for guest in guests:
            _assert_public_status(client, guest)
            assert len(_issuance_facts(case, guest).ticket_ids) == 1
    messages = _assert_mail_history(case, guests)
    assert len(messages) == 10 and set(messages.values()) == {1}
    assert len(case.gateway.register_calls) == len(case.gateway.status_calls) == 10
    assert _capacity(case)[type_id] == CapacityCounts(10, 0, 0)
    assert case.context.config.catalog_dir is not None
    catalog_path = case.context.config.catalog_dir / f"{case.context.sale_key}.json"
    catalog = json.loads(catalog_path.read_bytes())
    assert next(item for item in catalog["ticketTypes"] if item["typeId"] == type_id)["status"] == "sold_out"
