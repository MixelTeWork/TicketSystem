from __future__ import annotations

import logging
from datetime import datetime

from bafser import get_datetime_utc
from flask import has_app_context
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session, SessionTransaction

from data.background_job import BackgroundJob, JobKind
from data.event import Event
from data.sale import Sale
from utils.dates import as_utc_naive

_PENDING = "ticketsystem.catalog_pending"
_COMMITTED = "ticketsystem.catalog_committed"


def _publish_after_commit(sale: Sale) -> None:
    session = sale.db_sess
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        raise ValueError("Catalog update requires an active transaction")
    pending: dict[SessionTransaction, set[int]] = session.info.setdefault(_PENDING, {})
    pending.setdefault(transaction, set()).add(sale.id)


@sa_event.listens_for(Session, "after_commit")
def _catalog_committed(session: Session) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return
    pending: dict[SessionTransaction, set[int]] = session.info.get(_PENDING, {})
    identifiers = pending.pop(transaction, set())
    if not identifiers:
        return
    if transaction.parent is not None:
        pending.setdefault(transaction.parent, set()).update(identifiers)
    else:
        session.info.setdefault(_COMMITTED, set()).update(identifiers)


@sa_event.listens_for(Session, "after_transaction_end")
def _catalog_transaction_ended(session: Session, transaction: SessionTransaction) -> None:
    pending: dict[SessionTransaction, set[int]] = session.info.get(_PENDING, {})
    pending.pop(transaction, None)
    if not pending:
        session.info.pop(_PENDING, None)
    if transaction.parent is not None:
        return
    identifiers: set[int] = session.info.pop(_COMMITTED, set())
    if not identifiers or not has_app_context():
        return
    from data.public_catalog import publish_catalog
    from data.sales_config import get_sales_config

    config = get_sales_config()
    if config.catalog_dir is None or config.private_dir is None:
        return
    # The connection is already returned to the pool. A fresh publisher must not
    # wait for a connection still held by this same request's commit callback.
    for sale_id in sorted(identifiers):
        try:
            publish_catalog(sale_id, config=config)
        except Exception:
            # Publication is best effort here; the transactionally stored job remains.
            logging.exception("catalog_publish_failed sale_id=%s", sale_id)


def queue_catalog_update(event: Event, *, now: datetime | None = None) -> None:
    """Change the version and persist its publication signal in the writer's transaction."""
    event.require_for_update()
    session = event.db_sess
    sale = Sale.query(for_update=True, db_sess=session).filter_by(eventId=event.id).first()
    if sale is None:
        return
    sale.catalogVersion += 1
    BackgroundJob.enqueue(JobKind.publish_catalog, sale.id, now=as_utc_naive(now or get_datetime_utc()), db_sess=session)
    _publish_after_commit(sale)


def queue_initial_catalog(sale: Sale, *, now: datetime | None = None) -> None:
    """Publish a new/idempotently configured sale without changing its initial version."""
    sale.db_sess.flush()
    BackgroundJob.enqueue(JobKind.publish_catalog, sale.id, now=as_utc_naive(now or get_datetime_utc()), db_sess=sale.db_sess)
    _publish_after_commit(sale)
