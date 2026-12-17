from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from email.parser import BytesParser
from email.policy import SMTP
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from weakref import ReferenceType, ref

from bafser import Log, db_session as session_factory
import pytest
from sqlalchemy.exc import DBAPIError
from test_order_fulfillment import ISSUED_AT, OrderContext, _mark_paid
from test_order_fulfillment import paid_order as paid_order, reserved_order as reserved_order
from test_sales_commands import NOW, SalesContext, _cart, _intent
from test_sales_commands import sales_context as sales_context

from data.sales.jobs import BackgroundJob, JobKind, JobLease
from data.sales.delivery import DeliveryPart, DeliveryPartState
from data.sales.order import Order
import services.sales.delivery as delivery
from services.sales.delivery import DeliveryConfig, deliver_order, exhaust_order_delivery, retry_order_delivery
from services.sales.orders import issue_order
from data.sales.order import OrderItem
from services.sales.orders import reserve_order
from data.sales.states import DeliveryState
from data.ticket import Ticket
from integrations.mail import MailConfig, MailError, PngAttachment
from utils.ticket_rendering import RenderedTicket, RenderError, RenderLimits
from services.sales.spool import SpoolConfig

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session


START = ISSUED_AT + timedelta(minutes=1)


@pytest.fixture(autouse=True)
def delivery_app_context(app: Flask):
    with app.app_context():
        yield


class FakeMail:
    testing_only = True

    def __init__(self):
        self.messages: list[bytes] = []
        self.recipients: list[str] = []
        self.failures: list[str] = []
        self.before_send = None

    def send(self, message: bytes, recipient: str) -> None:
        self.messages.append(message)
        self.recipients.append(recipient)
        if self.before_send is not None:
            self.before_send()
        if self.failures:
            raise MailError(self.failures.pop(0))


class RendererDouble:
    calls: list[int] = []
    fingerprint_hook = None
    padding = 200
    resource_generation = 0
    error: RenderError | None = None

    def __init__(self, *, limits, reuse_resources=False):
        assert reuse_resources
        self.limits = limits

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def fingerprint(self, data, resources):
        if self.fingerprint_hook is not None:
            self.fingerprint_hook(data)
        document = json.dumps((asdict(data), asdict(resources), self.resource_generation), sort_keys=True, default=str)
        return hashlib.sha256(document.encode()).hexdigest()

    def prepare(self, data, resources):
        return SimpleNamespace(data=data, fingerprint=self.fingerprint(data, resources))

    def render_prepared(self, prepared):
        if self.error is not None:
            raise self.error
        data = prepared.data
        self.calls.append(data.ticket_id)
        png = b"\x89PNG\r\n\x1a\n" + (data.person_name or "").encode() + b"x" * self.padding
        return RenderedTicket(data.ticket_id, prepared.fingerprint, png)


@dataclass
class DeliveryCase:
    context: OrderContext
    config: DeliveryConfig
    lease: JobLease
    mail: FakeMail
    instant: datetime = START

    def run(self):
        result = deliver_order(self.context.order_id, lease=self.lease, config=self.config, transport=self.mail, now=self.instant)
        self.instant += timedelta(seconds=1)
        return result


def _claim(order_id: int, *, now: datetime = START) -> JobLease:
    with session_factory.create_session() as session:
        lease = BackgroundJob.claim(now=now, lease_seconds=3600, kinds=(JobKind.deliver_order,), db_sess=session)
        assert lease is not None and lease.reference_id == order_id
        session.commit()
        return lease


def _finish_job(case: DeliveryCase) -> None:
    with session_factory.create_session() as session:
        assert BackgroundJob.complete(case.lease, now=case.instant, db_sess=session)
        session.commit()


def _rows(session: Session, case: DeliveryCase) -> list[DeliveryPart]:
    session.rollback()
    return DeliveryPart.query(db_sess=session).filter_by(orderId=case.context.order_id).order_by(
        DeliveryPart.batchNumber, DeliveryPart.partNumber,
    ).all()


def _ticket_ids(session: Session, case: DeliveryCase) -> list[int]:
    session.rollback()
    return [ticket.id for ticket in Ticket.query(includeDeleted=True, db_sess=session).filter(
        Ticket.orderItemId.in_(case.context.item_ids),
    ).order_by(Ticket.id).all()]


def _complete(case: DeliveryCase, *, maximum: int = 50):
    for _ in range(maximum):
        outcome = case.run()
        if outcome.done:
            return outcome
        if outcome.error_code is not None:
            case.instant += timedelta(seconds=outcome.retry_after or 1)
    pytest.fail("Delivery did not finish within the bounded test loop")


@pytest.fixture
def renderer(monkeypatch):
    RendererDouble.calls = []
    RendererDouble.padding = 200
    RendererDouble.resource_generation = 0
    RendererDouble.error = None
    RendererDouble.fingerprint_hook = None
    monkeypatch.setattr(delivery, "TicketRenderBatch", RendererDouble)
    return RendererDouble


@pytest.fixture
def delivery_case(db_session: Session, paid_order: OrderContext, tmp_path: Path, renderer) -> DeliveryCase:
    assert issue_order(paid_order.order_id, now=ISSUED_AT).issued
    db_session.rollback()
    limits = RenderLimits(max_png_bytes=64 * 1024)
    config = DeliveryConfig(SpoolConfig(tmp_path / "spool-private", max_png_bytes=limits.max_png_bytes),
                            MailConfig("tickets@example.test", "support@example.test", 20 * 1024 * 1024), limits)
    return DeliveryCase(paid_order, config, _claim(paid_order.order_id), FakeMail())


def test_stable_plan_precedes_smtp_and_does_not_issue_tickets_again(db_session: Session, delivery_case: DeliveryCase, renderer):
    case = delivery_case
    identifiers = _ticket_ids(db_session, case)
    outcome = case.run()
    assert not outcome.done and outcome.error_code is None and not case.mail.messages
    rows = _rows(db_session, case)
    assert len(rows) == 1 and rows[0].state == DeliveryPartState.ready and rows[0].ticketIds == identifiers
    plan = rows[0].messageId, rows[0].createdAt, rows[0].ticketIds.copy()
    db_session.rollback()
    assert _complete(case).done and len(case.mail.messages) == 1
    rows = _rows(db_session, case)
    assert rows[0].state == DeliveryPartState.sent and rows[0].sentTicketIds == identifiers
    assert (rows[0].messageId, rows[0].createdAt, rows[0].ticketIds) == plan
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.issuedAt == ISSUED_AT and order.deliveryState == DeliveryState.sent
    assert case.mail.recipients == [order.buyerEmail]
    message = BytesParser(policy=SMTP).parsebytes(case.mail.messages[0])
    number = order.get_status_data()["orderNumber"]
    assert str(message["Subject"]) == f"Билеты к заказу #{number}"
    body = message.get_body(preferencelist=("plain",)).get_content()
    assert f"Заказ #{number}." in body and order.publicRef not in body
    assert len(renderer.calls) == len(identifiers) and _ticket_ids(db_session, case) == identifiers
    assert not list((case.config.spool.private_dir / "ticket-spool").glob("*.spool"))


@pytest.fixture
def twenty_ticket_case(
    db_session: Session, sales_context: SalesContext, tmp_path: Path, renderer,
) -> DeliveryCase:
    accepted = reserve_order(sales_context.sale_key, _intent(sales_context, _cart(
        sales_context, type_ids=(sales_context.type_ids[0],) * 20,
    )), config=sales_context.config, now=NOW)
    db_session.rollback()
    order = Order.query(db_sess=db_session).filter_by(publicRef=accepted["orderRef"]).one()
    items = OrderItem.query(db_sess=db_session).filter_by(orderId=order.id).order_by(OrderItem.position).all()
    context = OrderContext(order.id, sales_context.event_id, sales_context.sale_id,
                           tuple(item.id for item in items), tuple(item.typeId for item in items), order.total, 0, 0)
    _mark_paid(db_session, context)
    assert issue_order(context.order_id, now=ISSUED_AT).issued
    db_session.rollback()
    limits = RenderLimits(max_png_bytes=64 * 1024)
    config = DeliveryConfig(SpoolConfig(tmp_path / "private", max_png_bytes=limits.max_png_bytes),
                            MailConfig("tickets@example.test", "support@example.test", max_message_bytes=6000), limits)
    return DeliveryCase(context, config, _claim(context.order_id), FakeMail())


def test_smaller_cart_limit_preserves_old_delivery_and_resend(twenty_ticket_case: DeliveryCase, tmp_path: Path):
    from services.sales.config import SalesConfig
    from services.sales.runtime import build_sales_runtime

    case = twenty_ticket_case
    settings = SalesConfig(private_dir=tmp_path / "private", max_tickets=2)
    runtime = build_sales_runtime(settings, {
        "TICKETSYSTEM_SALES_SMTP_USERNAME": "tickets@example.test",
        "TICKETSYSTEM_SALES_SMTP_PASSWORD": "fake",
        "TICKETSYSTEM_SALES_MAIL_SUPPORT_EMAIL": "support@example.test",
        "TICKETSYSTEM_SALES_MAIL_MAX_MESSAGE_BYTES": "6000",
    })
    assert runtime.delivery is not None
    case.config = runtime.delivery
    assert _complete(case).error_code is None
    _finish_job(case)
    initial = len(case.mail.messages)
    assert initial > 1
    assert retry_order_delivery(case.context.order_id, resend_sent=True, now=case.instant)
    case.lease = _claim(case.context.order_id, now=case.instant)
    assert _complete(case).error_code is None
    for index, batch in enumerate((case.mail.messages[:initial], case.mail.messages[initial:])):
        assert all(str(BytesParser(policy=SMTP).parsebytes(raw)["Subject"]).endswith("(повторно)") == bool(index) for raw in batch)
        assert sum(len(list(BytesParser(policy=SMTP).parsebytes(raw).iter_attachments())) for raw in batch) == 20


def test_initial_twenty_ticket_plan_uses_actual_final_mime_sizes(
    db_session: Session, twenty_ticket_case: DeliveryCase, renderer,
):
    case = twenty_ticket_case
    outcome = _complete(case)
    assert outcome.error_code is None and 1 < len(case.mail.messages) < 20
    assert all(len(raw) <= case.config.mail.max_message_bytes for raw in case.mail.messages)
    filenames = []
    for raw in case.mail.messages:
        message = BytesParser(policy=SMTP).parsebytes(raw)
        filenames.extend(item.get_filename() for item in message.iter_attachments())
    assert filenames == [f"Билет {position}.png" for position in range(1, 21)]
    assert len(renderer.calls) == 20


@pytest.mark.parametrize(("resend", "padding", "raw_overflow"), (
    (False, 2200, True), (True, 2200, True), (True, 200, False),
), ids=("resource-growth", "explicit-resend", "resend-mime-overhead"))
def test_oversized_saved_part_bounds_png_reads_and_releases_bytes_before_repack(
    db_session: Session, twenty_ticket_case: DeliveryCase, renderer, monkeypatch,
    resend: bool, padding: int, raw_overflow: bool,
):
    case = twenty_ticket_case
    if resend:
        assert _complete(case).error_code is None
        _finish_job(case)
        assert retry_order_delivery(case.context.order_id, resend_sent=True, now=case.instant)
        case.lease = _claim(case.context.order_id, now=case.instant)
    else:
        for _ in range(len(case.context.item_ids)):
            assert not case.run().done
            planned = bool(_rows(db_session, case))
            db_session.rollback()
            if planned:
                break
        else:
            pytest.fail("The initial bounded preparation did not persist its plan")
    rows = _rows(db_session, case)
    selected = next(row for row in rows if row.state == DeliveryPartState.ready)
    selected_id, selected_count, next_batch = selected.id, len(selected.ticketIds), selected.batchNumber + 1
    plans = [(row.id, row.messageId, row.createdAt, row.ticketIds.copy(), row.source) for row in rows]
    sent_facts = [(row.id, row.messageId, row.sentAt, row.sentTicketIds.copy(), row.attempts)
                  for row in rows if row.state == DeliveryPartState.sent]
    identifiers = _ticket_ids(db_session, case)
    message_count = len(case.mail.messages)
    renderer.padding = padding
    renderer.resource_generation += 1
    loaded: list[ReferenceType[PngAttachment]] = []
    read_sizes: list[int] = []
    peak_png_bytes = 0
    repack_started = False
    original_attachment, original_pack = delivery._attachment, delivery._pack

    def tracked_attachment(*args, **kwargs):
        nonlocal peak_png_bytes
        attachment = original_attachment(*args, **kwargs)
        if not repack_started:
            if not any(reference() is not None for reference in loaded):
                loaded.clear()
                read_sizes.clear()
            loaded.append(ref(attachment))
            read_sizes.append(len(attachment.png))
            peak_png_bytes = max(peak_png_bytes, sum(
                len(item.png) for reference in loaded if (item := reference()) is not None
            ))
        return attachment

    def checked_repack(*args, **kwargs):
        nonlocal repack_started
        assert not repack_started and len(case.mail.messages) == message_count
        assert not any(reference() is not None for reference in loaded)
        repack_started = True
        return original_pack(*args, **kwargs)

    monkeypatch.setattr(delivery, "_attachment", tracked_attachment)
    monkeypatch.setattr(delivery, "_pack", checked_repack)
    assert _complete(case).error_code is None and repack_started
    if raw_overflow:
        assert len(loaded) < selected_count and sum(read_sizes) > case.config.mail.max_message_bytes
    else:
        assert len(loaded) == selected_count and sum(read_sizes) <= case.config.mail.max_message_bytes
    assert peak_png_bytes <= case.config.mail.max_message_bytes + max(read_sizes)
    messages = case.mail.messages[message_count:]
    assert len(messages) > 1 and all(len(raw) <= case.config.mail.max_message_bytes for raw in messages)
    filenames = [attachment.get_filename() for raw in messages for attachment in BytesParser(policy=SMTP).parsebytes(raw).iter_attachments()]
    assert filenames == [f"Билет {position}.png" for position in range(1, 21)]
    rows = _rows(db_session, case)
    by_id = {row.id: row for row in rows}
    assert by_id[selected_id].state == DeliveryPartState.superseded
    assert [(by_id[identifier].id, by_id[identifier].messageId, by_id[identifier].createdAt,
             by_id[identifier].ticketIds, by_id[identifier].source) for identifier, *_ in plans] == plans
    assert [(by_id[identifier].id, by_id[identifier].messageId, by_id[identifier].sentAt,
             by_id[identifier].sentTicketIds, by_id[identifier].attempts) for identifier, *_ in sent_facts] == sent_facts
    replacements = [row for row in rows if row.batchNumber == next_batch]
    assert replacements and all(row.state == DeliveryPartState.sent and row.source == "repack" for row in replacements)
    assert [identifier for row in replacements for identifier in row.sentTicketIds] == identifiers


def test_partial_failure_retry_keeps_sent_fact_and_message_id(db_session: Session, delivery_case: DeliveryCase, renderer):
    case = delivery_case
    renderer.padding = 900
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=6000))
    assert case.run().error_code is None
    rows = _rows(db_session, case)
    assert len(rows) >= 2
    db_session.rollback()
    assert case.run().error_code is None
    sent = _rows(db_session, case)[0]
    sent_fact = sent.messageId, sent.sentAt, sent.sentTicketIds.copy(), sent.attempts
    db_session.rollback()
    case.mail.failures = ["mail_unknown"]
    failed = case.run()
    assert not failed.done and failed.error_code == "mail_unknown"
    unknown_id = str(BytesParser(policy=SMTP).parsebytes(case.mail.messages[-1])["Message-ID"])
    case.instant += timedelta(seconds=case.config.retry_seconds)
    assert _complete(case).error_code is None
    assert sum(str(BytesParser(policy=SMTP).parsebytes(raw)["Message-ID"]) == unknown_id for raw in case.mail.messages) == 2
    sent = _rows(db_session, case)[0]
    assert (sent.messageId, sent.sentAt, sent.sentTicketIds, sent.attempts) == sent_fact


def test_name_and_link_change_invalidates_prepared_png_without_reissuing(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    assert not case.run().done
    identifiers = _ticket_ids(db_session, case)
    ticket = Ticket.get(identifiers[0], db_sess=db_session)
    ticket.personName = "Corrected visitor"
    ticket.personLink = "https://corrected.example/profile"
    db_session.commit()
    assert _complete(case).error_code is None
    files = list(BytesParser(policy=SMTP).parsebytes(case.mail.messages[0]).iter_attachments())
    corrected = next(file for file in files if file.get_filename() == "Билет 1.png")
    assert b"Corrected visitor" in corrected.get_payload(decode=True)
    assert renderer.calls.count(identifiers[0]) == 2 and _ticket_ids(db_session, case) == identifiers
    count = len(case.mail.messages)
    ticket = Ticket.get(identifiers[0], db_sess=db_session)
    ticket.personName = "After delivery"
    db_session.commit()
    assert case.run().done and len(case.mail.messages) == count


def test_deleted_ticket_is_excluded_from_sent_fact_and_every_deleted_order_skips_smtp(
    db_session: Session, delivery_case: DeliveryCase,
):
    case = delivery_case
    assert not case.run().done
    identifiers = _ticket_ids(db_session, case)
    for identifier in identifiers:
        ticket = Ticket.get(identifier, db_sess=db_session)
        ticket.deleted = True
    db_session.commit()
    outcome = _complete(case)
    assert outcome.done and outcome.error_code == "no_live_tickets" and not case.mail.messages
    assert all(row.state == DeliveryPartState.skipped and row.sentTicketIds is None for row in _rows(db_session, case))
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.deliveryState == DeliveryState.failed and order.issuedAt == ISSUED_AT


def test_all_deleted_before_preparation_records_skipped_fact_without_rendering(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    for identifier in _ticket_ids(db_session, case):
        Ticket.get(identifier, db_sess=db_session).deleted = True
    db_session.commit()
    outcome = _complete(case)
    assert outcome.error_code == "no_live_tickets" and not case.mail.messages and not renderer.calls
    row, = _rows(db_session, case)
    assert row.state == DeliveryPartState.skipped and row.completedAt is not None and row.sentAt is None


def test_single_deleted_ticket_does_not_discard_other_attachments(db_session: Session, delivery_case: DeliveryCase):
    case = delivery_case
    assert not case.run().done
    identifiers = _ticket_ids(db_session, case)
    ticket = Ticket.get(identifiers[1], db_sess=db_session)
    ticket.deleted = True
    db_session.commit()
    assert _complete(case).error_code is None
    rows = _rows(db_session, case)
    assert rows[0].ticketIds == identifiers and rows[0].sentTicketIds == [identifiers[0], identifiers[2]]


def test_growth_repacks_only_unsent_parts_and_preserves_history(db_session: Session, delivery_case: DeliveryCase, renderer):
    case = delivery_case
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=6000))
    assert not case.run().done
    rows = _rows(db_session, case)
    assert len(rows) == 1
    old_message_id = rows[0].messageId
    db_session.rollback()
    renderer.padding = 1100
    # A changed name makes each previous PNG obsolete, while larger PNGs remain individually valid.
    for identifier in _ticket_ids(db_session, case):
        Ticket.get(identifier, db_sess=db_session).personName += " changed"
    db_session.commit()
    assert not case.run().done and not case.mail.messages
    rows = _rows(db_session, case)
    assert rows[0].state == DeliveryPartState.superseded and rows[0].messageId == old_message_id
    assert all(row.batchNumber == 2 for row in rows[1:]) and len(rows) > 2
    db_session.rollback()
    assert _complete(case).error_code is None
    assert all("повторно" not in str(BytesParser(policy=SMTP).parsebytes(raw)["Subject"]) for raw in case.mail.messages)


def test_repacking_unsent_tickets_after_partial_success_marks_continuation(db_session: Session, twenty_ticket_case: DeliveryCase):
    case = twenty_ticket_case
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=10500))
    for _ in range(len(case.context.item_ids) + 2):
        assert not case.run().done
        if case.mail.messages:
            break
    assert len(case.mail.messages) == 1
    first = _rows(db_session, case)[0]
    assert first.state == DeliveryPartState.sent
    db_session.rollback()
    # The next delivery no longer fits, but single attachments do.
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=5000))
    assert _complete(case).error_code is None
    messages = [BytesParser(policy=SMTP).parsebytes(raw) for raw in case.mail.messages]
    assert len(messages) > 2 and "продолжение" not in messages[0]["Subject"]
    assert all(str(message["Subject"]).endswith("(продолжение)") for message in messages[1:])
    assert sum(len(list(message.iter_attachments())) for message in messages) == 20


def test_partial_success_is_preserved_when_remaining_png_exceeds_mime_limit(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    renderer.padding = 900
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=6000))
    assert not case.run().done
    rows = _rows(db_session, case)
    assert len(rows) == 2 and len(rows[0].ticketIds) == 2
    db_session.rollback()
    assert not case.run().done
    row = _rows(db_session, case)[0]
    sent_fact = row.id, row.messageId, row.sentAt, row.sentTicketIds.copy()
    remaining = [identifier for part in _rows(db_session, case)[1:] for identifier in part.ticketIds]
    # One remaining PNG can no longer fit; the earlier accepted fact must survive.
    db_session.rollback()
    renderer.padding = 5000
    for identifier in remaining:
        Ticket.get(identifier, db_sess=db_session).personName += " changed"
    db_session.commit()
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=5000))
    outcome = case.run()
    assert outcome.done and outcome.error_code == "delivery_part_too_large"
    row = _rows(db_session, case)[0]
    assert (row.id, row.messageId, row.sentAt, row.sentTicketIds) == sent_fact
    assert len(case.mail.messages) == 1


def test_single_oversized_png_is_durable_and_financial_attention_is_preserved(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    order = Order.get(case.context.order_id, db_sess=db_session)
    order.attentionCode = "payment_manual_review"
    db_session.commit()
    renderer.padding = 5000
    case.config = replace(case.config, mail=replace(case.config.mail, max_message_bytes=5000))
    outcome = case.run()
    assert outcome.done and outcome.error_code == "delivery_part_too_large" and not case.mail.messages
    db_session.rollback()
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.deliveryState == DeliveryState.failed and order.attentionCode == "payment_manual_review"


def test_expired_job_never_sends_and_fresh_clock_is_read_after_blocking_reads(
    db_session: Session, delivery_case: DeliveryCase, monkeypatch,
):
    case = delivery_case
    assert not case.run().done
    original = delivery.lock_order_tickets
    instant = case.instant

    def blocked_read(items, session):
        nonlocal instant
        value = original(items, session)
        instant = case.lease.lease_until + timedelta(seconds=1)
        return value

    monkeypatch.setattr(delivery, "lock_order_tickets", blocked_read)
    monkeypatch.setattr(delivery, "get_datetime_utc", lambda: instant)
    outcome = deliver_order(case.context.order_id, lease=case.lease, config=case.config, transport=case.mail)
    assert not outcome.done and outcome.error_code == "delivery_lease_lost" and not case.mail.messages
    assert all(row.state == DeliveryPartState.ready for row in _rows(db_session, case))


def test_commit_unknown_before_smtp_never_authorizes_sending(delivery_case: DeliveryCase, monkeypatch):
    case = delivery_case
    assert not case.run().done
    original = delivery._claim_sending

    def unknown(*args, **kwargs):
        assert original(*args, **kwargs)
        raise DBAPIError("hidden", {}, OSError("private-must-not-leak"), connection_invalidated=True)

    monkeypatch.setattr(delivery, "_claim_sending", unknown)
    outcome = case.run()
    assert not outcome.done and outcome.error_code == "delivery_database_unknown" and not case.mail.messages


def test_restart_after_unknown_sending_commit_reuses_message_id_after_lease_expiry(
    db_session: Session, delivery_case: DeliveryCase, monkeypatch,
):
    case = delivery_case
    assert not case.run().done
    original = delivery._claim_sending

    def unknown(*args, **kwargs):
        assert original(*args, **kwargs)
        raise DBAPIError("hidden", {}, OSError("private-must-not-leak"), connection_invalidated=True)

    monkeypatch.setattr(delivery, "_claim_sending", unknown)
    assert case.run().error_code == "delivery_database_unknown"
    row, = _rows(db_session, case)
    message_id = row.messageId
    db_session.rollback()
    monkeypatch.setattr(delivery, "_claim_sending", original)
    case.instant = case.lease.lease_until + timedelta(seconds=1)
    case.lease = _claim(case.context.order_id, now=case.instant)
    assert _complete(case).error_code is None and len(case.mail.messages) == 1
    assert str(BytesParser(policy=SMTP).parsebytes(case.mail.messages[0])["Message-ID"]) == message_id


def test_acceptance_commit_unknown_is_resolved_by_fresh_sent_fact(
    db_session: Session, delivery_case: DeliveryCase, monkeypatch,
):
    case = delivery_case
    assert not case.run().done
    original = delivery.retry_sales_transaction
    raised = False

    def unknown_finish(operation):
        nonlocal raised
        result = original(operation)
        if operation.__name__ == "finish" and not raised:
            raised = True
            raise DBAPIError("hidden", {}, OSError("private-must-not-leak"), connection_invalidated=True)
        return result

    monkeypatch.setattr(delivery, "retry_sales_transaction", unknown_finish)
    assert _complete(case).error_code is None and len(case.mail.messages) == 1
    assert all(row.state == DeliveryPartState.sent for row in _rows(db_session, case))


def test_stale_resources_or_current_ticket_after_sending_commit_prevent_smtp(
    db_session: Session, delivery_case: DeliveryCase, monkeypatch,
):
    case = delivery_case
    assert not case.run().done
    original = delivery._claim_sending
    identifier = _ticket_ids(db_session, case)[0]
    db_session.rollback()

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        with session_factory.create_session() as session:
            ticket = Ticket.get(identifier, db_sess=session)
            ticket.personName = "Changed after sending commit"
            session.commit()
        return result

    monkeypatch.setattr(delivery, "_claim_sending", changed)
    assert not case.run().done and not case.mail.messages
    monkeypatch.setattr(delivery, "_claim_sending", original)
    case.instant += timedelta(seconds=case.config.retry_seconds)
    assert _complete(case).error_code is None


def test_resource_change_during_final_current_db_read_is_checked_after_wait(
    delivery_case: DeliveryCase, renderer, monkeypatch,
):
    case = delivery_case
    assert not case.run().done
    original = delivery._read

    def changed_resource(*args, **kwargs):
        snapshot = original(*args, **kwargs)
        if any(part.state == DeliveryPartState.sending for part in snapshot.parts):
            renderer.resource_generation += 1
        return snapshot

    monkeypatch.setattr(delivery, "_read", changed_resource)
    assert not case.run().done and not case.mail.messages
    monkeypatch.setattr(delivery, "_read", original)
    case.instant += timedelta(seconds=case.config.retry_seconds)
    assert _complete(case).error_code is None


def test_transmission_is_outside_db_locks_and_sent_parts_do_not_auto_resend(
    db_session: Session, delivery_case: DeliveryCase,
):
    case = delivery_case
    assert not case.run().done
    identifier = _ticket_ids(db_session, case)[0]
    db_session.rollback()

    def update_during_smtp():
        with session_factory.create_session() as session:
            ticket = Ticket.get(identifier, for_update=True, db_sess=session)
            ticket.personName = "Changed after SMTP started"
            session.commit()

    case.mail.before_send = update_during_smtp
    assert _complete(case).error_code is None and len(case.mail.messages) == 1


def test_retry_and_explicit_resend_are_distinct_and_active_job_is_not_overwritten(
    db_session: Session, delivery_case: DeliveryCase,
):
    case = delivery_case
    assert not retry_order_delivery(case.context.order_id, resend_sent=True, now=case.instant)
    assert _complete(case).error_code is None
    _finish_job(case)
    assert not retry_order_delivery(case.context.order_id, now=case.instant)
    assert retry_order_delivery(case.context.order_id, resend_sent=True, now=case.instant)
    original_message_id = str(BytesParser(policy=SMTP).parsebytes(case.mail.messages[0])["Message-ID"])
    case.lease = _claim(case.context.order_id, now=case.instant)
    assert _complete(case).error_code is None and len(case.mail.messages) == 2
    resent_message_id = str(BytesParser(policy=SMTP).parsebytes(case.mail.messages[1])["Message-ID"])
    assert original_message_id != resent_message_id
    rows = _rows(db_session, case)
    assert len(rows) == 2 and rows[0].state == rows[1].state == DeliveryPartState.sent and rows[1].source == "resend"
    assert rows[0].sentTicketIds == rows[1].sentTicketIds


def test_durable_render_error_can_be_retried_without_financial_mutation(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    renderer.error = RenderError("unsupported_glyph")
    outcome = case.run()
    assert outcome.done and outcome.error_code == "unsupported_glyph" and not case.mail.messages
    _finish_job(case)
    renderer.error = None
    assert retry_order_delivery(case.context.order_id, now=case.instant)
    case.lease = _claim(case.context.order_id, now=case.instant)
    assert _complete(case).error_code is None
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.issuedAt == ISSUED_AT and order.attentionCode is None


def test_job_retry_records_the_operator_through_delivery_delegation(db_session: Session, delivery_case: DeliveryCase, renderer):
    from services.sales.admin import retry_job

    case = delivery_case
    renderer.error = RenderError("unsupported_glyph")
    assert case.run().done
    _finish_job(case)
    job = BackgroundJob.query(db_sess=db_session).filter_by(kind=JobKind.deliver_order, referenceId=case.context.order_id).one()
    assert not retry_job(job.id, operator="Alice", failed_generation=job.generation + 1)
    assert retry_job(job.id, operator="Alice")
    db_session.rollback()
    logs = Log.query(db_sess=db_session).filter_by(tableName=Order.__tablename__, recordId=case.context.order_id).all()
    changes = [dict((key, new) for key, _old, new in row.changes) for row in logs]
    assert any(entry.get("source") == "operator_delivery_retry" and entry.get("operator") == "Alice" for entry in changes)


def test_expired_png_cache_is_rendered_again_with_same_durable_message_id(
    db_session: Session, delivery_case: DeliveryCase, renderer,
):
    case = delivery_case
    assert not case.run().done
    row, = _rows(db_session, case)
    message_id = row.messageId
    db_session.rollback()
    case.instant = START + timedelta(days=1)
    case.lease = _claim(case.context.order_id, now=case.instant)
    assert _complete(case).error_code is None
    assert len(renderer.calls) == 2 * len(case.context.item_ids)
    assert str(BytesParser(policy=SMTP).parsebytes(case.mail.messages[0])["Message-ID"]) == message_id


def test_production_rejects_fake_transport(app: Flask, delivery_case: DeliveryCase, monkeypatch):
    monkeypatch.setitem(app.config, "TESTING", False)
    outcome = delivery_case.run()
    assert outcome.done and outcome.error_code == "mail_transport_unavailable" and not delivery_case.mail.messages


def test_exhaustion_handler_fences_stale_generation_and_preserves_financial_attention(
    db_session: Session, delivery_case: DeliveryCase,
):
    case = delivery_case
    assert not case.run().done
    order = Order.get(case.context.order_id, db_sess=db_session)
    order.attentionCode = "payment_manual_review"
    BackgroundJob.enqueue(JobKind.deliver_order, case.context.order_id, now=case.instant, db_sess=db_session)
    db_session.commit()
    exhaust_order_delivery(case.context.order_id, error_code="mail_unavailable", now=case.instant, lease=case.lease)
    rows = _rows(db_session, case)
    assert all(row.state == DeliveryPartState.ready for row in rows)
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.attentionCode == "payment_manual_review"


def test_exhaustion_marks_only_unfinished_delivery_and_never_erases_sent_fact(
    db_session: Session, delivery_case: DeliveryCase,
):
    case = delivery_case
    assert _complete(case).error_code is None
    exhaust_order_delivery(case.context.order_id, error_code="spool_unavailable", now=case.instant, lease=case.lease)
    row, = _rows(db_session, case)
    assert row.state == DeliveryPartState.sent and row.sentTicketIds is not None
    order = Order.get(case.context.order_id, db_sess=db_session)
    assert order.deliveryState == DeliveryState.sent
