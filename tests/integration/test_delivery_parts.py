from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import sqlite3
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from data.sales.delivery import DeliveryPart, DeliveryPartState
from data.sales.order import Order
from services.sales.orders import issue_order
from data.sales.order import OrderItem
from data.ticket import Ticket
from test_order_fulfillment import ISSUED_AT, OrderContext, paid_order as paid_order, reserved_order as reserved_order
from test_sales_commands import sales_context as sales_context

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


NOW = ISSUED_AT + timedelta(minutes=1)


@dataclass(frozen=True)
class DeliveryOrder:
    order_id: int
    ticket_ids: tuple[int, ...]


@pytest.fixture
def issued_order(db_session: Session, paid_order: OrderContext) -> DeliveryOrder:
    assert issue_order(paid_order.order_id, now=ISSUED_AT).issued
    db_session.rollback()
    tickets = db_session.execute(
        select(Ticket.id).join(OrderItem, Ticket.orderItemId == OrderItem.id)
        .where(OrderItem.orderId == paid_order.order_id).order_by(OrderItem.position)
    ).scalars().all()
    assert len(tickets) == len(paid_order.item_ids) == 3
    return DeliveryOrder(paid_order.order_id, tuple(tickets))


def _new_part(
    context: DeliveryOrder, *, batch: int = 1, number: int = 1, count: int = 1,
    ticket_ids: tuple[int, ...] | None = None, source: str = "initial",
) -> DeliveryPart:
    return DeliveryPart(
        orderId=context.order_id, batchNumber=batch, partNumber=number, partCount=count,
        ticketIds=list(context.ticket_ids if ticket_ids is None else ticket_ids),
        messageId=f"<{uuid4()}@delivery.example.test>", source=source,
        createdAt=NOW, updatedAt=NOW, runAfter=NOW,
    )


def _row(session: Session, part_id: int) -> dict[str, object]:
    return dict(session.execute(select(DeliveryPart.__table__).where(DeliveryPart.id == part_id)).one()._mapping)


def _purchase_history(session: Session) -> dict[str, list[dict[str, object]]]:
    return {
        model.__tablename__: [dict(row._mapping) for row in session.execute(select(model.__table__).order_by(model.id))]
        for model in (Order, OrderItem, Ticket)
    }


def _complete(part: DeliveryPart, state: DeliveryPartState) -> None:
    part.state = state
    part.leaseToken = None
    part.leaseUntil = None
    part.updatedAt = NOW + timedelta(seconds=3)
    part.completedAt = NOW + timedelta(seconds=3)
    if state == DeliveryPartState.sent:
        part.sentAt = NOW + timedelta(seconds=3)
        part.sentTicketIds = list(part.ticketIds)


def test_partial_delivery_retry_and_completion_preserve_the_issued_purchase(db_session: Session, issued_order: DeliveryOrder):
    before = _purchase_history(db_session)
    first = _new_part(issued_order, count=2, ticket_ids=issued_order.ticket_ids[:1])
    second = _new_part(issued_order, number=2, count=2, ticket_ids=issued_order.ticket_ids[1:])
    db_session.add_all([first, second])
    db_session.commit()
    first_id, second_id, message_id = first.id, second.id, first.messageId
    assert first.state == second.state == DeliveryPartState.ready
    assert first.attempts == 0 and first.sentTicketIds is None
    # JSON null is not a missing SMTP result: the CHECK contract needs SQL NULL.
    assert db_session.scalar(select(DeliveryPart.sentTicketIds.is_(None)).where(DeliveryPart.id == first_id)) is True

    first.state = DeliveryPartState.sending
    first.attempts = 1
    first.leaseToken = str(uuid4())
    first.leaseUntil = NOW + timedelta(minutes=2)
    db_session.commit()
    first.state = DeliveryPartState.ready
    first.leaseToken = None
    first.leaseUntil = None
    first.lastErrorCode = "smtp_unavailable"
    first.runAfter = NOW + timedelta(minutes=1)
    first.updatedAt = NOW + timedelta(seconds=1)
    db_session.commit()
    assert first.messageId == message_id and first.ticketIds == list(issued_order.ticket_ids[:1])
    assert first.completedAt is None and first.sentAt is None and first.sentTicketIds is None

    first.state = DeliveryPartState.sending
    first.attempts = 2
    first.leaseToken = str(uuid4())
    first.leaseUntil = NOW + timedelta(minutes=3)
    db_session.commit()
    _complete(first, DeliveryPartState.sent)
    first.lastErrorCode = None
    _complete(second, DeliveryPartState.skipped)
    second.lastErrorCode = "tickets_deleted"
    db_session.commit()
    db_session.expire_all()
    assert _row(db_session, first_id)["sentTicketIds"] == list(issued_order.ticket_ids[:1])
    assert _row(db_session, first_id)["messageId"] == message_id
    assert _row(db_session, second_id)["sentTicketIds"] is None
    assert _purchase_history(db_session) == before


def test_plan_creation_claim_and_acceptance_obey_the_outer_rollback(db_session: Session, issued_order: DeliveryOrder):
    purchase_before = _purchase_history(db_session)
    abandoned = _new_part(issued_order)
    db_session.add(abandoned)
    db_session.flush()
    assert db_session.query(DeliveryPart).count() == 1
    db_session.rollback()
    assert db_session.query(DeliveryPart).count() == 0

    part = _new_part(issued_order)
    db_session.add(part)
    db_session.commit()
    part_id = part.id
    before = _row(db_session, part_id)
    part.state = DeliveryPartState.sending
    part.attempts = 1
    part.leaseToken = str(uuid4())
    part.leaseUntil = NOW + timedelta(minutes=2)
    db_session.flush()
    db_session.rollback()
    assert _row(db_session, part_id) == before

    _complete(part, DeliveryPartState.sent)
    db_session.flush()
    db_session.rollback()
    assert _row(db_session, part_id) == before
    assert _purchase_history(db_session) == purchase_before


@pytest.mark.parametrize("expired", [False, True])
def test_persisted_plan_cannot_be_retargeted_or_renumbered(db_session: Session, issued_order: DeliveryOrder, expired: bool):
    part = _new_part(issued_order)
    db_session.add(part)
    db_session.commit()
    part_id = part.id
    original = _row(db_session, part_id)
    changes: tuple[tuple[str, object], ...] = (
        ("orderId", issued_order.order_id + 1000), ("batchNumber", 2), ("partNumber", 2), ("partCount", 2),
        ("ticketIds", list(reversed(issued_order.ticket_ids))), ("messageId", "<replacement@delivery.example.test>"),
        ("source", "repack"), ("createdAt", NOW + timedelta(seconds=1)),
    )
    for field, value in changes:
        if expired:
            db_session.expire(part)
        else:
            db_session.refresh(part)
        setattr(part, field, value)
        with pytest.raises(ValueError, match="plan is immutable"):
            db_session.flush()
        db_session.rollback()
        assert _row(db_session, part_id) == original, field


@pytest.mark.parametrize("operation", ["append", "remove", "reorder"])
def test_in_place_json_edits_cannot_change_planned_membership_or_order(
    db_session: Session, issued_order: DeliveryOrder, operation: str,
):
    part = _new_part(issued_order)
    db_session.add(part)
    db_session.commit()
    part_id = part.id
    original = _row(db_session, part_id)
    if operation == "append":
        part.ticketIds.append(issued_order.ticket_ids[0])
    elif operation == "remove":
        part.ticketIds.pop()
    else:
        part.ticketIds.reverse()
    with pytest.raises(ValueError, match="plan is immutable"):
        db_session.flush()
    db_session.rollback()
    assert _row(db_session, part_id) == original


def test_repacking_or_explicit_resend_adds_history_instead_of_rewriting_it(db_session: Session, issued_order: DeliveryOrder):
    original = _new_part(issued_order)
    db_session.add(original)
    db_session.commit()
    original_id, original_message = original.id, original.messageId
    _complete(original, DeliveryPartState.superseded)
    repacked = _new_part(issued_order, batch=2, source="repack")
    resend = _new_part(issued_order, batch=3, source="resend")
    db_session.add_all([repacked, resend])
    db_session.commit()
    assert original.id == original_id and original.messageId == original_message
    assert original.state == DeliveryPartState.superseded
    assert len({original.messageId, repacked.messageId, resend.messageId}) == 3
    assert [row.batchNumber for row in db_session.query(DeliveryPart).order_by(DeliveryPart.batchNumber)] == [1, 2, 3]


@pytest.mark.parametrize("collision", ["part_number", "message_id"])
def test_duplicate_part_identity_rolls_back_without_replacing_history(db_session: Session, issued_order: DeliveryOrder, collision: str):
    original = _new_part(issued_order)
    db_session.add(original)
    db_session.commit()
    part_id = original.id
    before = _row(db_session, part_id)
    duplicate = _new_part(issued_order, batch=2 if collision == "message_id" else 1)
    if collision == "message_id":
        duplicate.messageId = original.messageId
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(DeliveryPart).count() == 1
    assert _row(db_session, part_id) == before


@pytest.mark.parametrize("invalid_ids", [[], [0], [-1], [True], ["1"], [1, 1]])
def test_new_plan_rejects_empty_duplicate_or_non_ticket_identifiers(
    db_session: Session, issued_order: DeliveryOrder, invalid_ids: list[object],
):
    before = _purchase_history(db_session)
    part = _new_part(issued_order)
    setattr(part, "ticketIds", invalid_ids)
    db_session.add(part)
    with pytest.raises(ValueError, match="unique positive ticket IDs"):
        db_session.flush()
    db_session.rollback()
    assert db_session.query(DeliveryPart).count() == 0
    assert _purchase_history(db_session) == before


@pytest.mark.parametrize("terminal", [DeliveryPartState.sent, DeliveryPartState.skipped, DeliveryPartState.superseded])
@pytest.mark.parametrize("expired", [False, True])
def test_completed_part_refuses_retries_diagnostics_or_result_rewrites(
    db_session: Session, issued_order: DeliveryOrder, terminal: DeliveryPartState, expired: bool,
):
    part = _new_part(issued_order)
    db_session.add(part)
    db_session.flush()
    _complete(part, terminal)
    db_session.commit()
    part_id = part.id
    before = _row(db_session, part_id)
    changes: list[tuple[str, object]] = [
        ("lastErrorCode", "smtp_unavailable"), ("updatedAt", NOW + timedelta(minutes=10)),
        ("runAfter", NOW + timedelta(minutes=10)), ("attempts", 1),
        ("completedAt", None), ("state", DeliveryPartState.ready), ("leaseToken", str(uuid4())),
    ]
    if terminal == DeliveryPartState.sent:
        changes.extend([("sentAt", None), ("sentTicketIds", [])])
    for field, value in changes:
        if expired:
            db_session.expire(part)
        else:
            db_session.refresh(part)
        # Assign without reading any expired attribute: the guard must load the
        # previous terminal state itself before allowing an UPDATE.
        setattr(part, field, value)
        with pytest.raises(ValueError, match="history is immutable"):
            db_session.flush()
        db_session.rollback()
        assert _row(db_session, part_id) == before, field


def test_sent_ticket_ids_cannot_be_edited_in_place(db_session: Session, issued_order: DeliveryOrder):
    part = _new_part(issued_order)
    db_session.add(part)
    db_session.flush()
    _complete(part, DeliveryPartState.sent)
    db_session.commit()
    part_id = part.id
    before = _row(db_session, part_id)
    assert part.sentTicketIds is not None
    part.sentTicketIds.pop()
    with pytest.raises(ValueError, match="history is immutable"):
        db_session.flush()
    db_session.rollback()
    assert _row(db_session, part_id) == before


@pytest.mark.parametrize("state", list(DeliveryPartState))
def test_hard_delete_cannot_remove_pending_or_completed_mail_history(
    db_session: Session, issued_order: DeliveryOrder, state: DeliveryPartState,
):
    part = _new_part(issued_order)
    if state in (DeliveryPartState.sent, DeliveryPartState.skipped, DeliveryPartState.superseded):
        _complete(part, state)
    else:
        part.state = state
        if state == DeliveryPartState.sending:
            part.leaseToken = str(uuid4())
            part.leaseUntil = NOW + timedelta(minutes=2)
    db_session.add(part)
    db_session.commit()
    part_id = part.id
    before, purchase_before = _row(db_session, part_id), _purchase_history(db_session)
    db_session.delete(part)
    with pytest.raises(ValueError, match="cannot be deleted"):
        db_session.flush()
    db_session.rollback()
    assert _row(db_session, part_id) == before
    assert _purchase_history(db_session) == purchase_before


@pytest.mark.parametrize("changes", [
    pytest.param({"batchNumber": 0}, id="positive-batch"),
    pytest.param({"partNumber": 0}, id="positive-part"),
    pytest.param({"partNumber": 2}, id="part-within-count"),
    pytest.param({"partCount": 0}, id="positive-part-count"),
    pytest.param({"attempts": -1}, id="nonnegative-attempts"),
    pytest.param({"source": "automatic"}, id="known-source"),
    pytest.param({"state": "unknown"}, id="known-state"),
    pytest.param({"state": "sending"}, id="sending-needs-lease"),
    pytest.param({"state": "sending", "leaseToken": "a" * 36}, id="sending-needs-expiry"),
    pytest.param({"state": "sending", "leaseUntil": NOW}, id="sending-needs-token"),
    pytest.param({"leaseToken": "a" * 36, "leaseUntil": NOW}, id="ready-cannot-own-lease"),
    pytest.param({"state": "failed", "leaseToken": "a" * 36, "leaseUntil": NOW}, id="failed-cannot-own-lease"),
    pytest.param({"sentAt": NOW}, id="ready-cannot-have-acceptance-time"),
    pytest.param({"sentTicketIds": []}, id="ready-cannot-have-acceptance-ids"),
    pytest.param({"state": "sent", "sentTicketIds": [1], "completedAt": NOW}, id="sent-needs-acceptance-time"),
    pytest.param({"state": "sent", "sentAt": NOW, "completedAt": NOW}, id="sent-needs-acceptance-ids"),
    pytest.param({"state": "sent", "sentAt": NOW, "sentTicketIds": [1]}, id="sent-needs-completion-time"),
    pytest.param({"state": "skipped"}, id="skipped-needs-completion-time"),
    pytest.param({"state": "superseded"}, id="superseded-needs-completion-time"),
    pytest.param({"completedAt": NOW}, id="ready-cannot-be-completed"),
    pytest.param({"state": "failed", "completedAt": NOW}, id="failed-cannot-be-completed"),
])
def test_database_rejects_inconsistent_lease_or_delivery_facts(
    db_session: Session, issued_order: DeliveryOrder, changes: dict[str, object],
):
    part = _new_part(issued_order)
    db_session.add(part)
    db_session.commit()
    part_id = part.id
    before = _row(db_session, part_id)
    # Exercise CHECK constraints even for a writer bypassing ORM event hooks.
    with pytest.raises(DBAPIError) as error:
        db_session.execute(DeliveryPart.__table__.update().where(DeliveryPart.id == part_id).values(**changes))
    native_error = error.value.orig
    assert native_error is not None
    dialect = db_session.get_bind().dialect.name
    if dialect == "mysql":
        assert native_error.args[0] == 3819
    else:
        assert dialect == "sqlite"
        assert isinstance(error.value, IntegrityError)
        assert isinstance(native_error, sqlite3.IntegrityError)
        assert "CHECK constraint failed" in str(native_error)
    db_session.rollback()
    assert _row(db_session, part_id) == before
