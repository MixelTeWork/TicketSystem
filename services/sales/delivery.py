from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from bafser import Log, db_session, get_datetime_utc
from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from data.font import Font
from data.sales.delivery import DeliveryPart, DeliveryPartState
from data.sales.jobs import BackgroundJob, JobKind, JobLease, JobState
from data.sales.order import Order, format_order_number
from data.sales.states import DeliveryState, FulfillmentState
from data.ticket_type import TicketType
from integrations.mail import MailConfig, MailError, MailPartData, MailTransport, PngAttachment, build_ticket_message
from services.sales.config import MAX_ORDER_ITEMS, get_sales_config
from services.sales.orders import complete_ticket_links, lock_order, lock_order_items, lock_order_tickets, retry_sales_transaction
from services.sales.spool import SpoolConfig, SpoolError, delete_spooled_png, get_spooled_png_size, load_spooled_png, store_spooled_png
from services.sales.ticket_files import publish_ticket_files
from utils.dates import as_utc_naive
from utils.diagnostics import describe_failure
from utils.ticket_rendering import RenderError, RenderLimits, TicketRenderBatch, TicketRenderData, TicketRenderResources, ticket_pattern_font_ids

_TERMINAL = (DeliveryPartState.sent, DeliveryPartState.skipped, DeliveryPartState.superseded)
_SAFE_CODE = re.compile(r"[a-z0-9_]{1,64}\Z")
_PERMANENT_MAIL_ERRORS = frozenset(
    (
        "mail_invalid_message",
        "mail_authentication_failed",
        "mail_tls_unavailable",
        "mail_tls_failed",
        "mail_recipient_rejected",
        "mail_rejected",
    )
)


@dataclass(frozen=True)
class DeliveryConfig:
    spool: SpoolConfig
    mail: MailConfig
    render_limits: RenderLimits = RenderLimits()
    retry_seconds: int = 60
    max_attempts: int = 8
    prepare_tickets_per_call: int = 4

    def __post_init__(self) -> None:
        if (
            any(
                type(value) is not int or value < 1
                for value in (
                    self.retry_seconds,
                    self.max_attempts,
                    self.prepare_tickets_per_call,
                )
            )
            or self.prepare_tickets_per_call > MAX_ORDER_ITEMS
        ):
            raise ValueError("Invalid delivery limits")
        png_limit = min(self.render_limits.max_png_bytes, self.spool.max_png_bytes, self.mail.png_budget)
        if png_limit < 8:
            raise ValueError("The message limit leaves no room for a PNG attachment")
        # Restrict encoded output once; this does not silently resize or degrade a ticket.
        if png_limit != self.render_limits.max_png_bytes:
            object.__setattr__(self, "render_limits", replace(self.render_limits, max_png_bytes=png_limit))


@dataclass(frozen=True)
class DeliveryOutcome:
    done: bool
    retry_after: int | None = None
    error_code: str | None = None


def deliver_order(
    order_id: int,
    *,
    lease: JobLease,
    config: DeliveryConfig,
    transport: MailTransport,
    now: datetime | None = None,
) -> DeliveryOutcome:
    """Prepare a bounded portion or send one durable part, with every external IO outside DB sessions."""
    if type(order_id) is not int or order_id < 1 or lease.kind != JobKind.deliver_order or lease.reference_id != order_id:
        return DeliveryOutcome(True, error_code="delivery_invalid_request")
    if getattr(transport, "testing_only", True) and not current_app.testing:
        return DeliveryOutcome(True, error_code="mail_transport_unavailable")
    selected: _Part | None = None
    try:
        snapshot = _read(order_id, config, lease, now)
        pending = tuple(part for part in snapshot.parts if part.state not in _TERMINAL)
        if snapshot.parts and not pending:
            code = "no_live_tickets" if all(part.state == DeliveryPartState.skipped for part in snapshot.parts) else None
            return DeliveryOutcome(True, error_code=code)
        if pending:
            selected = pending[0]
            if selected.state == DeliveryPartState.failed:
                return DeliveryOutcome(True, error_code=selected.error_code or "delivery_part_failed")
            instant = _now(now)
            if selected.state == DeliveryPartState.sending and selected.lease_until is not None and selected.lease_until > instant:
                return DeliveryOutcome(False, max(1, int((selected.lease_until - instant).total_seconds())))
            if selected.run_after > instant:
                return DeliveryOutcome(False, max(1, int((selected.run_after - instant).total_seconds())))
        identifiers = tuple(
            entry.data.ticket_id
            for entry in snapshot.tickets
            if not entry.deleted and (selected is None or entry.data.ticket_id in selected.ticket_ids)
        )
        if not identifiers:
            return _skip(snapshot, selected, config=config, lease=lease, now=now)
        fingerprints = _prepare(snapshot, identifiers, config, now)
        if fingerprints is None:
            return DeliveryOutcome(False, 1)
        if selected is None:
            created_at = _now(now)
            groups = _pack(snapshot, identifiers, fingerprints, config, batch=1, created_at=created_at, now=now)
            if _persist_plan(snapshot, groups, config=config, lease=lease, source="initial", created_at=created_at, now=now):
                logging.info("sales_delivery_plan order_id=%s tickets=%s parts=%s", order_id, len(identifiers), len(groups))
                _publish_initial_tickets(snapshot, fingerprints, config, now)
            return DeliveryOutcome(False, 1)
        message = _build_part_message(snapshot, selected, identifiers, fingerprints, config, now)
        if message is None:
            remaining = tuple(
                entry.data.ticket_id
                for entry in snapshot.tickets
                if not entry.deleted and any(entry.data.ticket_id in part.ticket_ids for part in pending)
            )
            fingerprints = _prepare(snapshot, remaining, config, now)
            if fingerprints is None:
                return DeliveryOutcome(False, 1)
            created_at = _now(now)
            groups = _pack(snapshot, remaining, fingerprints, config, batch=selected.batch + 1, created_at=created_at, now=now)
            _persist_plan(snapshot, groups, config=config, lease=lease, source="repack", created_at=created_at, now=now)
            return DeliveryOutcome(False, 1)
        if not _claim_sending(snapshot, selected, config=config, lease=lease, now=now):
            return DeliveryOutcome(False, 1)
        if not _verify_before_send(snapshot, selected, fingerprints, config=config, lease=lease, now=now):
            _mark_part(order_id, selected.identifier, lease=lease, config=config, now=now, code="delivery_content_changed", retryable=True)
            return DeliveryOutcome(False, 1)
        transport.send(message, snapshot.buyer_email)
        logging.info("sales_smtp_accepted order_id=%s part_id=%s part=%s/%s tickets=%s bytes=%s",
                     order_id, selected.identifier, selected.number, selected.count, len(identifiers), len(message))
        if not _finish_sent(snapshot, selected, identifiers, config=config, lease=lease, now=now):
            return DeliveryOutcome(False, config.retry_seconds, "delivery_ack_unknown")
        for identifier in identifiers:
            delete_spooled_png(identifier, fingerprints[identifier], config=config.spool)
        return DeliveryOutcome(False, 1)
    except (RenderError, SpoolError, MailError, _DeliveryError) as error:
        if isinstance(error, RenderError):
            retryable = error.retryable
        elif isinstance(error, _DeliveryError):
            retryable = error.retryable
        else:
            retryable = error.code not in _PERMANENT_MAIL_ERRORS and error.code not in (
                "delivery_part_too_large",
                "spool_invalid_input",
                "spool_invalid_png",
            )
        logging.warning(
            "sales_delivery_error order_id=%s job_id=%s part_id=%s code=%s retryable=%s %s",
            order_id, lease.job_id, selected.identifier if selected else None, error.code, retryable, describe_failure(error),
        )
        if error.code != "delivery_lease_lost":
            _mark_part(
                order_id,
                selected.identifier if selected is not None else None,
                lease=lease,
                config=config,
                now=now,
                code=error.code,
                retryable=retryable,
            )
        return DeliveryOutcome(not retryable, config.retry_seconds if retryable else None, error.code)
    except DBAPIError as error:
        logging.error("sales_delivery_database_error order_id=%s job_id=%s %s", order_id, lease.job_id, describe_failure(error))
        return DeliveryOutcome(False, config.retry_seconds, "delivery_database_unknown")


def retry_order_delivery(
    order_id: int, *, resend_sent: bool = False, operator: str = "console", now: datetime | None = None, failed_generation: int | None = None,
) -> bool:
    """Developer intent only: retry unfinished parts or explicitly request a new immutable resend batch."""
    if (
        type(order_id) is not int
        or order_id < 1
        or type(resend_sent) is not bool
        or not isinstance(operator, str)
        or not 1 <= len(operator.strip()) <= 128
        or any(ord(character) < 32 or ord(character) == 127 for character in operator)
    ):
        return False

    def retry(session: Session) -> bool:
        locked = lock_order(session, order_id=order_id)
        if locked is None or locked.order.issuedAt is None or locked.order.fulfillmentState != FulfillmentState.issued:
            return False
        event, order = locked.event, locked.order
        items = lock_order_items(order, session)
        tickets = lock_order_tickets(items, session)
        if not complete_ticket_links(event, items, tickets):
            return False
        parts = _parts(order_id, session)
        job = BackgroundJob.query(for_update=True, db_sess=session).filter_by(kind=JobKind.deliver_order, referenceId=order_id).first()
        instant = _now(now)
        if any(part.state == DeliveryPartState.sending and part.leaseUntil is not None and part.leaseUntil > instant for part in parts):
            return False
        if job is not None and job.state == JobState.leased and job.leaseUntil is not None and job.leaseUntil > instant:
            return False
        if failed_generation is not None and (job is None or job.state != JobState.failed or job.generation != failed_generation):
            return False
        if resend_sent:
            by_item = {ticket.orderItemId: ticket for ticket in tickets}
            identifiers = [by_item[item.id].id for item in items if not by_item[item.id].deleted]
            if not identifiers:
                return False
            for part in parts:
                if part.state not in _TERMINAL:
                    part.state = DeliveryPartState.superseded
                    part.completedAt = part.updatedAt = instant
                    part.leaseToken = part.leaseUntil = None
            batch = 1 if not parts else parts[0].batchNumber + 1
            session.add(
                DeliveryPart(
                    orderId=order.id,
                    batchNumber=batch,
                    partNumber=1,
                    partCount=1,
                    ticketIds=identifiers,
                    messageId=_message_id(order.id, batch, 1),
                    source="resend",
                    createdAt=instant,
                    updatedAt=instant,
                    runAfter=instant,
                )
            )
        else:
            pending = [part for part in parts if part.state not in _TERMINAL]
            if parts and not pending:
                return False
            for part in pending:
                part.state = DeliveryPartState.ready
                part.attempts = 0
                part.lastErrorCode = None
                part.runAfter = part.updatedAt = instant
                part.leaseToken = part.leaseUntil = None
        order.deliveryState = DeliveryState.partial if _has_sent(order.id, session) else DeliveryState.pending
        BackgroundJob.enqueue(JobKind.deliver_order, order.id, now=instant, db_sess=session)
        Log.updated(
            order,
            None,
            changes=[
                ("source", None, "operator_delivery_resend" if resend_sent else "operator_delivery_retry"),
                ("operator", None, operator.strip()),
            ],
            now=instant,
            commit=False,
            db_sess=session,
        )
        return True

    return retry_sales_transaction(retry)


def exhaust_order_delivery(order_id: int, *, error_code: str, now: datetime | None = None, lease: JobLease | None = None) -> None:
    """Keep durable delivery attention separate from financial/payment attention."""
    if type(order_id) is not int or order_id < 1 or not isinstance(error_code, str) or _SAFE_CODE.fullmatch(error_code) is None:
        raise ValueError("Invalid delivery error code")

    def exhaust(session: Session) -> None:
        locked = lock_order(session, order_id=order_id)
        if locked is None:
            return
        order = locked.order
        parts = _parts(order_id, session)
        if lease is not None and not _job_is_current(lease, session, now):
            return
        instant = _now(now)
        for part in parts:
            if part.state not in _TERMINAL:
                part.state = DeliveryPartState.failed
                part.lastErrorCode = error_code
                part.updatedAt = instant
                part.leaseToken = part.leaseUntil = None
        has_sent = _has_sent(order_id, session)
        if parts:
            _state(order, parts, has_sent)
        else:
            order.deliveryState = DeliveryState.partial if has_sent else DeliveryState.failed

    retry_sales_transaction(exhaust)


class _DeliveryError(Exception):
    def __init__(self, code: str, *, retryable: bool = False):
        self.code = code
        self.retryable = retryable
        super().__init__(code)


@dataclass(frozen=True)
class _TicketInput:
    data: TicketRenderData
    resources: TicketRenderResources
    deleted: bool
    position: int | None


@dataclass(frozen=True)
class _Part:
    identifier: int
    batch: int
    number: int
    count: int
    ticket_ids: tuple[int, ...]
    message_id: str
    source: str
    created_at: datetime
    state: DeliveryPartState
    attempts: int
    run_after: datetime
    lease_token: str | None
    lease_until: datetime | None
    error_code: str | None


@dataclass(frozen=True)
class _Snapshot:
    order_id: int
    order_ref: str
    files_expire_at: datetime
    buyer_email: str = field(repr=False)
    tickets: tuple[_TicketInput, ...]
    parts: tuple[_Part, ...]
    has_sent: bool
    repeated: bool
    continuation: bool


def _now(value: datetime | None) -> datetime:
    return as_utc_naive(get_datetime_utc() if value is None else value).replace(microsecond=0)


def _parts(order_id: int, session: Session) -> list[DeliveryPart]:
    latest = session.execute(
        select(DeliveryPart.batchNumber).where(DeliveryPart.orderId == order_id).order_by(DeliveryPart.batchNumber.desc()).limit(1).with_for_update(),
    ).scalar_one_or_none()
    if latest is None:
        return []
    return (
        DeliveryPart.query(for_update=True, db_sess=session)
        .filter_by(orderId=order_id, batchNumber=latest)
        .order_by(
            DeliveryPart.partNumber,
        )
        .limit(1001)
        .all()
    )


def _has_sent(order_id: int, session: Session) -> bool:
    return (
        session.execute(
            select(DeliveryPart.id)
            .where(DeliveryPart.orderId == order_id, DeliveryPart.state == DeliveryPartState.sent)
            .limit(1)
            .with_for_update(read=True),
        ).first()
        is not None
    )


def _job_is_current(lease: JobLease, session: Session, now: datetime | None) -> bool:
    job = BackgroundJob.get(lease.job_id, for_update=True, db_sess=session)
    instant = _now(now)
    return (
        job is not None
        and job.kind == JobKind.deliver_order
        and job.referenceId == lease.reference_id
        and job.state == JobState.leased
        and job.leaseToken == lease.token
        and job.generation == lease.generation
        and job.claimedGeneration == lease.generation
        and job.leaseUntil is not None
        and job.leaseUntil > instant
        and as_utc_naive(lease.lease_until) > instant
    )


def _validate_parts(parts: list[DeliveryPart], ticket_ids: tuple[int, ...]) -> None:
    if not parts:
        return
    if len(parts) > len(ticket_ids) or any(part.partCount != len(parts) or part.partNumber != number for number, part in enumerate(parts, 1)):
        raise _DeliveryError("delivery_plan_inconsistent")
    ticket_order = {identifier: index for index, identifier in enumerate(ticket_ids)}
    membership: set[int] = set()
    positions: list[int] = []
    for part in parts:
        if (
            not isinstance(part.ticketIds, list)
            or not part.ticketIds
            or part.source != parts[0].source
            or any(type(identifier) is not int or identifier not in ticket_order for identifier in part.ticketIds)
            or len(set(part.ticketIds)) != len(part.ticketIds)
            or membership.intersection(part.ticketIds)
        ):
            raise _DeliveryError("delivery_plan_inconsistent")
        membership.update(part.ticketIds)
        positions.extend(ticket_order[identifier] for identifier in part.ticketIds)
        if part.state == DeliveryPartState.sent and (
            not isinstance(part.sentTicketIds, list)
            or not part.sentTicketIds
            or any(type(identifier) is not int for identifier in part.sentTicketIds)
            or not set(part.sentTicketIds).issubset(part.ticketIds)
            or len(set(part.sentTicketIds)) != len(part.sentTicketIds)
            or [identifier for identifier in part.ticketIds if identifier in part.sentTicketIds] != part.sentTicketIds
        ):
            raise _DeliveryError("delivery_plan_inconsistent")
    if positions != sorted(positions):
        raise _DeliveryError("delivery_plan_inconsistent")


def _snapshot(session: Session, order_id: int, config: DeliveryConfig, *, lease: JobLease | None, now: datetime | None) -> _Snapshot:
    locked = lock_order(session, order_id=order_id)
    if locked is None:
        raise _DeliveryError("delivery_order_missing")
    event, order = locked.event, locked.order
    if order.issuedAt is None or order.fulfillmentState != FulfillmentState.issued:
        raise _DeliveryError("delivery_not_issued")
    items = lock_order_items(order, session)
    if len(items) > MAX_ORDER_ITEMS:
        raise _DeliveryError("delivery_resource_limit")
    tickets = lock_order_tickets(items, session)
    if not complete_ticket_links(event, items, tickets):
        raise _DeliveryError("delivery_links_inconsistent")
    identifiers = sorted({ticket.typeId for ticket in tickets})
    variants = (
        TicketType.query(includeDeleted=True, for_update=True, db_sess=session)
        .filter(TicketType.id.in_(identifiers))
        .order_by(
            TicketType.id,
        )
        .all()
    )
    if len(variants) != len(identifiers):
        raise _DeliveryError("delivery_links_inconsistent")
    by_type = {variant.id: variant.refresh_current_relations(event) for variant in variants}
    roots = (Path(current_app.config["IMAGES_FOLDER"]), Path(current_app.config["FONTS_FOLDER"]))
    resources: dict[int, TicketRenderResources] = {}
    for variant in variants:
        image = variant._image_for_update(session)
        pattern = variant.pattern if not variant.deleted and image is not None and not image.deleted else None
        font_ids = ticket_pattern_font_ids(pattern, config.render_limits.max_objects)
        fonts = []
        if font_ids and len(font_ids) <= config.render_limits.max_fonts:
            fonts = Font.query(includeDeleted=True, for_update=True, db_sess=session).filter(Font.id.in_(font_ids)).order_by(Font.id).all()
        resources[variant.id] = TicketRenderResources(
            image_path=image.get_path() if image is not None and pattern is not None else None,
            pattern=pattern,
            font_paths={font.id: font.get_path() for font in fonts if not font.deleted},
            allowed_roots=roots,
        )
    by_item = {ticket.orderItemId: ticket for ticket in tickets}
    inputs = []
    for item in items:
        ticket = by_item[item.id]
        variant = by_type[ticket.typeId]
        inputs.append(
            _TicketInput(
                TicketRenderData(
                    ticket_id=ticket.id,
                    code=ticket.code,
                    person_name=ticket.personName,
                    person_link=ticket.personLink,
                    promocode=ticket.promocode,
                    price=ticket.price,
                    event_name=event.name,
                    type_name=variant.name,
                    valid_dates=tuple(variant.valid_dates),
                ),
                resources[ticket.typeId],
                ticket.deleted,
                item.position if len(items) > 1 else None,
            )
        )
    parts = _parts(order.id, session)
    _validate_parts(parts, tuple(entry.data.ticket_id for entry in inputs))
    has_sent = _has_sent(order.id, session)
    # Repacking can happen before the first email as well as during a requested resend.
    repeated = bool(parts and parts[0].source == "resend")
    continuation = False
    if parts and parts[0].source == "repack":
        # The latest explicit resend starts its own sequence of numbered emails.
        history = session.execute(
            select(DeliveryPart.source, DeliveryPart.state)
            .where(DeliveryPart.orderId == order.id, DeliveryPart.batchNumber < parts[0].batchNumber)
            .order_by(DeliveryPart.batchNumber.desc())
        )
        for source, state in history:
            continuation |= state == DeliveryPartState.sent
            if source == "resend":
                repeated = True
                break
    if lease is not None and not _job_is_current(lease, session, now):
        raise _DeliveryError("delivery_lease_lost", retryable=True)
    return _Snapshot(
        order.id,
        order.publicRef,
        min(order.accessExpiresAt, order.createdAt + timedelta(days=1)),
        order.buyerEmail,
        tuple(inputs),
        tuple(
            _Part(
                part.id,
                part.batchNumber,
                part.partNumber,
                part.partCount,
                tuple(part.ticketIds),
                part.messageId,
                part.source,
                part.createdAt,
                part.state,
                part.attempts,
                part.runAfter,
                part.leaseToken,
                part.leaseUntil,
                part.lastErrorCode,
            )
            for part in parts
        ),
        has_sent,
        repeated,
        continuation,
    )


def _read(order_id: int, config: DeliveryConfig, lease: JobLease, now: datetime | None) -> _Snapshot:
    with db_session.create_session() as session:
        return _snapshot(session, order_id, config, lease=lease, now=now)


def _state(order: Order, parts: list[DeliveryPart], has_sent: bool) -> None:
    if any(part.state == DeliveryPartState.failed for part in parts):
        order.deliveryState = DeliveryState.partial if has_sent else DeliveryState.failed
    elif parts and all(part.state in _TERMINAL for part in parts):
        if any(part.state == DeliveryPartState.sent for part in parts):
            order.deliveryState = DeliveryState.sent
        else:
            order.deliveryState = DeliveryState.partial if has_sent else DeliveryState.failed
    else:
        order.deliveryState = DeliveryState.partial if has_sent else DeliveryState.pending


def _message_id(order_id: int, batch: int, number: int) -> str:
    return f"<{uuid5(NAMESPACE_URL, f'ticketsystem-delivery:{order_id}:{batch}:{number}').hex}@tickets.invalid>"


def _mail_part(snapshot: _Snapshot, message_id: str, created_at: datetime, number: int, count: int, *, repacking: bool = False) -> MailPartData:
    continuation = snapshot.continuation or (repacking and any(part.state == DeliveryPartState.sent for part in snapshot.parts))
    return MailPartData(format_order_number(snapshot.order_id), snapshot.buyer_email, message_id, created_at, number, count,
                        repeated=snapshot.repeated, continuation=continuation)


def _prepare(snapshot: _Snapshot, identifiers: tuple[int, ...], config: DeliveryConfig, now: datetime | None) -> dict[int, str] | None:
    fingerprints: dict[int, str] = {}
    rendered = 0
    with TicketRenderBatch(limits=config.render_limits, reuse_resources=True) as batch:
        for entry in snapshot.tickets:
            identifier = entry.data.ticket_id
            if entry.deleted or identifier not in identifiers:
                continue
            prepared = batch.prepare(entry.data, entry.resources)
            fingerprint = prepared.fingerprint
            if load_spooled_png(identifier, fingerprint, now=_now(now), config=config.spool) is None:
                if rendered >= config.prepare_tickets_per_call:
                    return None
                result = batch.render_prepared(prepared)
                store_spooled_png(identifier, fingerprint, result.png, now=_now(now), config=config.spool)
                rendered += 1
                del result
            fingerprints[identifier] = fingerprint
            del prepared
    return fingerprints


def _attachment(entry: _TicketInput, fingerprints: dict[int, str], config: DeliveryConfig, now: datetime | None) -> PngAttachment:
    identifier = entry.data.ticket_id
    png = load_spooled_png(identifier, fingerprints[identifier], now=_now(now), config=config.spool)
    if png is None:
        raise _DeliveryError("delivery_cache_changed", retryable=True)
    return PngAttachment(entry.position, entry.data.code, png)


def _publish_initial_tickets(snapshot: _Snapshot, fingerprints: dict[int, str], config: DeliveryConfig, now: datetime | None) -> None:
    # Only the initial plan publishes a copy. Corrections, retries and refunds do not rewrite it.
    def images():
        for entry in snapshot.tickets:
            if not entry.deleted:
                attachment = _attachment(entry, fingerprints, config, now)
                yield entry.position or 1, entry.data.person_name or "", entry.data.type_name, attachment.png

    try:
        publish_ticket_files(
            get_sales_config(), snapshot.order_ref, snapshot.files_expire_at, len(snapshot.tickets), images(), now=_now(now),
        )
    except (OSError, SpoolError, _DeliveryError) as error:
        # A failed web copy must not interrupt delivery or expose private filenames in the logs.
        logging.error("ticket_publication_failed order_id=%s %s", snapshot.order_id, describe_failure(error))


def _build_part_message(
    snapshot: _Snapshot,
    part: _Part,
    identifiers: tuple[int, ...],
    fingerprints: dict[int, str],
    config: DeliveryConfig,
    now: datetime | None,
) -> bytes | None:
    entries = {entry.data.ticket_id: entry for entry in snapshot.tickets}
    attachments: list[PngAttachment] = []
    png_bytes = 0
    for identifier in identifiers:
        attachment = _attachment(entries[identifier], fingerprints, config, now)
        attachments.append(attachment)
        png_bytes += len(attachment.png)
        # MIME encoding cannot fit raw PNGs that already exceed its budget.
        if png_bytes > config.mail.max_message_bytes:
            return None
    metadata = _mail_part(snapshot, part.message_id, part.created_at, part.number, part.count)
    try:
        return build_ticket_message(metadata, tuple(attachments), config=config.mail)
    except MailError as error:
        if error.code != "delivery_part_too_large":
            raise
    # The caller repacks after this scope releases PNGs and the MIME traceback.
    return None


def _pack(
    snapshot: _Snapshot,
    identifiers: tuple[int, ...],
    fingerprints: dict[int, str],
    config: DeliveryConfig,
    *,
    batch: int,
    created_at: datetime,
    now: datetime | None,
) -> tuple[tuple[int, ...], ...]:
    entries = {entry.data.ticket_id: entry for entry in snapshot.tickets}
    groups: list[tuple[int, ...]] = []
    pending: list[int] = []
    estimated = 2048
    for identifier in identifiers:
        size = get_spooled_png_size(identifier, fingerprints[identifier], now=_now(now), config=config.spool)
        if size is None:
            raise _DeliveryError("delivery_cache_changed", retryable=True)
        encoded = 4 * ((size + 2) // 3)
        cost = encoded + 2 * ((encoded + 75) // 76) + 512
        if pending and estimated + cost > config.mail.max_message_bytes:
            groups.append(tuple(pending))
            pending = []
            estimated = 2048
        pending.append(identifier)
        estimated += cost
    if pending:
        groups.append(tuple(pending))

    # Serialize each completed portion once. If metadata defeats the estimate,
    # split that portion and check the new final numbering before persisting it.
    for _ in range(len(identifiers)):
        for number, group in enumerate(groups, 1):
            metadata = _mail_part(snapshot, _message_id(snapshot.order_id, batch, number), created_at, number, len(groups), repacking=True)
            attachments = tuple(_attachment(entries[identifier], fingerprints, config, now) for identifier in group)
            try:
                build_ticket_message(metadata, attachments, config=config.mail)
            except MailError as error:
                if error.code != "delivery_part_too_large" or len(group) == 1:
                    raise
                middle = len(group) // 2
                groups[number - 1 : number] = (group[:middle], group[middle:])
                break
            finally:
                del attachments
        else:
            return tuple(groups)
    raise _DeliveryError("delivery_pack_unstable")


def _same_content(first: _Snapshot, second: _Snapshot) -> bool:
    return (first.order_id, first.buyer_email, first.tickets) == (second.order_id, second.buyer_email, second.tickets)


def _persist_plan(
    snapshot: _Snapshot,
    groups: tuple[tuple[int, ...], ...],
    *,
    config: DeliveryConfig,
    lease: JobLease,
    source: str,
    created_at: datetime,
    now: datetime | None,
) -> bool:
    def persist(session: Session) -> bool:
        current = _snapshot(session, snapshot.order_id, config, lease=lease, now=now)
        if not _same_content(snapshot, current) or current.parts != snapshot.parts:
            return False
        order = Order.get(snapshot.order_id, for_update=True, db_sess=session)
        if order is None:
            return False
        instant = _now(now)
        for previous in _parts(order.id, session):
            if previous.state not in _TERMINAL:
                previous.state = DeliveryPartState.superseded
                previous.completedAt = instant
                previous.updatedAt = instant
                previous.leaseToken = previous.leaseUntil = None
        batch = 1 if not snapshot.parts else snapshot.parts[0].batch + 1
        for number, identifiers in enumerate(groups, 1):
            session.add(
                DeliveryPart(
                    orderId=order.id,
                    batchNumber=batch,
                    partNumber=number,
                    partCount=len(groups),
                    ticketIds=list(identifiers),
                    messageId=_message_id(order.id, batch, number),
                    source=source,
                    createdAt=created_at,
                    updatedAt=instant,
                    runAfter=instant,
                )
            )
        order.deliveryState = DeliveryState.partial if snapshot.has_sent else DeliveryState.pending
        return True

    return retry_sales_transaction(persist)


def _mark_part(
    order_id: int,
    part_id: int | None,
    *,
    lease: JobLease,
    config: DeliveryConfig,
    now: datetime | None,
    code: str,
    retryable: bool,
) -> None:
    def mark(session: Session) -> None:
        locked = lock_order(session, order_id=order_id)
        if locked is None:
            return
        order = locked.order
        parts = _parts(order_id, session)
        if not _job_is_current(lease, session, now):
            return
        part = next((part for part in parts if part.id == part_id), None)
        if part is not None and part.state not in _TERMINAL:
            if part.state == DeliveryPartState.sending and part.leaseToken != lease.token:
                return
            part.state = DeliveryPartState.ready if retryable and part.attempts < config.max_attempts else DeliveryPartState.failed
            part.lastErrorCode = code
            part.runAfter = _now(now) + timedelta(seconds=config.retry_seconds)
            part.updatedAt = _now(now)
            part.leaseToken = part.leaseUntil = None
        has_sent = _has_sent(order_id, session)
        if part is None and not retryable:
            order.deliveryState = DeliveryState.partial if has_sent else DeliveryState.failed
        else:
            _state(order, parts, has_sent)

    retry_sales_transaction(mark)


def _skip(snapshot: _Snapshot, part: _Part | None, *, config: DeliveryConfig, lease: JobLease, now: datetime | None) -> DeliveryOutcome:
    def skip(session: Session) -> bool:
        current = _snapshot(session, snapshot.order_id, config, lease=lease, now=now)
        if not _same_content(snapshot, current) or current.parts != snapshot.parts:
            return False
        order = Order.get(snapshot.order_id, for_update=True, db_sess=session)
        if order is None:
            return False
        instant = _now(now)
        if part is None:
            session.add(
                DeliveryPart(
                    orderId=order.id,
                    batchNumber=1,
                    partNumber=1,
                    partCount=1,
                    ticketIds=[entry.data.ticket_id for entry in snapshot.tickets],
                    messageId=_message_id(order.id, 1, 1),
                    source="initial",
                    createdAt=instant,
                    updatedAt=instant,
                    runAfter=instant,
                    state=DeliveryPartState.skipped,
                    completedAt=instant,
                    lastErrorCode="no_live_tickets",
                )
            )
            order.deliveryState = DeliveryState.failed
        else:
            row = DeliveryPart.get(part.identifier, for_update=True, db_sess=session)
            if row is None or row.state in _TERMINAL:
                return False
            row.state = DeliveryPartState.skipped
            row.completedAt = row.updatedAt = instant
            row.leaseToken = row.leaseUntil = None
            row.lastErrorCode = "no_live_tickets"
            _state(order, _parts(order.id, session), _has_sent(order.id, session))
        return True

    if not retry_sales_transaction(skip):
        return DeliveryOutcome(False, 1)
    return DeliveryOutcome(False, 1)


def _claim_sending(snapshot: _Snapshot, part: _Part, *, config: DeliveryConfig, lease: JobLease, now: datetime | None) -> bool:
    # A lost acknowledgement of this COMMIT never authorizes SMTP in this caller.
    with db_session.create_session() as session:
        current = _snapshot(session, snapshot.order_id, config, lease=lease, now=now)
        if not _same_content(snapshot, current) or current.parts != snapshot.parts:
            return False
        row = DeliveryPart.get(part.identifier, for_update=True, db_sess=session)
        instant = _now(now)
        if row is None or row.state in _TERMINAL or row.state == DeliveryPartState.failed or row.runAfter > instant:
            return False
        if row.state == DeliveryPartState.sending and row.leaseUntil is not None and row.leaseUntil > instant:
            return False
        if row.attempts >= config.max_attempts:
            raise _DeliveryError("delivery_attempts_exhausted")
        row.state = DeliveryPartState.sending
        row.attempts += 1
        row.leaseToken = lease.token
        row.leaseUntil = as_utc_naive(lease.lease_until)
        row.updatedAt = instant
        session.commit()
        return True


def _resources_match(snapshot: _Snapshot, fingerprints: dict[int, str], config: DeliveryConfig) -> bool:
    with TicketRenderBatch(limits=config.render_limits, reuse_resources=True) as batch:
        for entry in snapshot.tickets:
            if entry.data.ticket_id in fingerprints and batch.fingerprint(entry.data, entry.resources) != fingerprints[entry.data.ticket_id]:
                return False
    return True


def _verify_before_send(
    snapshot: _Snapshot,
    part: _Part,
    fingerprints: dict[int, str],
    *,
    config: DeliveryConfig,
    lease: JobLease,
    now: datetime | None,
) -> bool:
    if not _resources_match(snapshot, fingerprints, config):
        return False
    current = _read(snapshot.order_id, config, lease, now)
    row = next((row for row in current.parts if row.identifier == part.identifier), None)
    if (
        not _same_content(snapshot, current)
        or row is None
        or row.state != DeliveryPartState.sending
        or row.lease_token != lease.token
        or row.lease_until is None
    ):
        return False
    # The current DB read may have waited on another transaction while a local
    # resource changed. Check resources again after closing that transaction.
    return _resources_match(current, fingerprints, config) and row.lease_until > _now(now)


def _finish_sent(
    snapshot: _Snapshot,
    part: _Part,
    identifiers: tuple[int, ...],
    *,
    config: DeliveryConfig,
    lease: JobLease,
    now: datetime | None,
) -> bool:
    def finish(session: Session) -> bool:
        locked = lock_order(session, order_id=snapshot.order_id)
        if locked is None:
            return False
        order = locked.order
        parts = _parts(order.id, session)
        row = next((row for row in parts if row.id == part.identifier), None)
        if row is not None and row.state == DeliveryPartState.sent:
            return tuple(row.sentTicketIds or ()) == identifiers
        if row is None or row.state != DeliveryPartState.sending or row.leaseToken != lease.token or not _job_is_current(lease, session, now):
            return False
        instant = _now(now)
        if row.leaseUntil is None or row.leaseUntil <= instant:
            return False
        row.state = DeliveryPartState.sent
        row.sentAt = row.completedAt = row.updatedAt = instant
        row.sentTicketIds = list(identifiers)
        row.lastErrorCode = None
        row.leaseToken = row.leaseUntil = None
        _state(order, parts, True)
        return True

    try:
        return retry_sales_transaction(finish)
    except DBAPIError as error:
        if not error.connection_invalidated:
            raise
        # Only a fresh committed fact can resolve unknown acceptance persistence.
        with db_session.create_session() as session:
            row = DeliveryPart.get(part.identifier, for_update=True, db_sess=session)
            return row is not None and row.state == DeliveryPartState.sent and tuple(row.sentTicketIds or ()) == identifiers
