from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from services.sales.catalog import queue_catalog_update
from data.event import Event
from data.sales.sale import Sale
from services.sales.config import SalesConfig

if TYPE_CHECKING:
    from flask import Flask
    from sqlalchemy.orm import Session

    from data.user import User

NOW = datetime(2026, 11, 19, 12)


@dataclass(frozen=True)
class PublicationContext:
    event_id: int
    sale_id: int
    original_version: int
    calls: list[tuple[int, int]]


@pytest.fixture
def publication_context(app: Flask, db_session: Session, admin: User, user_factory, tmp_path: Path, monkeypatch):
    from bafser import db_session as session_factory

    from data import Roles

    seller = user_factory("publication-owner", "Seller", Roles.owner)
    event = Event.new(admin, "Transactional catalog", date(2026, 12, 1))
    Event.get(event.id, for_update=True, db_sess=db_session)
    sale = Sale.configure(admin, event, seller)
    db_session.flush()
    identifiers = event.id, sale.id, sale.catalogVersion
    db_session.commit()
    config = SalesConfig(
        enabled=True, seller_id=seller.id, public_origin="https://example.test",
        catalog_dir=tmp_path / "public", private_dir=tmp_path / "private",
    )
    # Accessing seller.id after commit can start a new fixture transaction.
    db_session.rollback()
    monkeypatch.setitem(app.config, "SALES_CONFIG", config)
    calls: list[tuple[int, int]] = []
    engine = session_factory.get_engine()
    baseline_checked_out = engine.pool.checkedout()

    def published(sale_id: int, *, config: SalesConfig):
        # An after_commit callback alone still owns its transaction's connection.
        # Publication must run later, after the whole outer transaction has ended.
        assert db_session.get_transaction() is None
        assert engine.pool.checkedout() == baseline_checked_out
        with session_factory.create_session() as reader:
            current = Sale.get(sale_id, db_sess=reader)
            assert current is not None
            calls.append((sale_id, current.catalogVersion))
        return True

    monkeypatch.setattr("services.sales.catalog.publish_catalog", published)
    with app.app_context():
        yield PublicationContext(*identifiers, calls)


def _touch(session: Session, context: PublicationContext) -> None:
    event = Event.get(context.event_id, for_update=True, db_sess=session)
    assert event is not None
    queue_catalog_update(event, now=NOW)


def test_publication_waits_for_commit_and_coalesces_transaction_changes(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    _touch(db_session, context)
    _touch(db_session, context)
    assert context.calls == []

    db_session.commit()

    assert context.calls == [(context.sale_id, context.original_version + 2)]


def test_rolled_back_changes_never_publish(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    _touch(db_session, context)
    db_session.rollback()
    db_session.commit()

    assert context.calls == []
    assert Sale.get(context.sale_id, db_sess=db_session).catalogVersion == context.original_version


def test_released_savepoint_publishes_only_after_outer_commit(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    with db_session.begin_nested():
        _touch(db_session, context)
    assert context.calls == []

    db_session.commit()

    assert context.calls == [(context.sale_id, context.original_version + 1)]


def test_released_savepoint_followed_by_outer_rollback_never_publishes(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    with db_session.begin_nested():
        _touch(db_session, context)
    db_session.rollback()
    db_session.commit()

    assert context.calls == []


def test_rolled_back_savepoint_does_not_publish_even_when_outer_commits(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    with pytest.raises(RuntimeError, match="discard nested change"):
        with db_session.begin_nested():
            _touch(db_session, context)
            raise RuntimeError("discard nested change")
    db_session.commit()

    assert context.calls == []
    assert Sale.get(context.sale_id, db_sess=db_session).catalogVersion == context.original_version


def test_nested_rollback_preserves_the_outer_publication_signal(db_session: Session, publication_context: PublicationContext):
    context = publication_context
    _touch(db_session, context)
    with pytest.raises(RuntimeError, match="discard nested change"):
        with db_session.begin_nested():
            _touch(db_session, context)
            raise RuntimeError("discard nested change")
    assert context.calls == []

    db_session.commit()

    assert context.calls == [(context.sale_id, context.original_version + 1)]


def test_publication_failure_leaves_successful_commit_and_durable_recovery_job(
    db_session: Session, publication_context: PublicationContext, monkeypatch, caplog,
):
    from data.sales.jobs import BackgroundJob, JobKind, JobState

    context = publication_context

    def fail_publish(*args, **kwargs):
        raise OSError("disposable test output unavailable")

    monkeypatch.setattr("services.sales.catalog.publish_catalog", fail_publish)
    _touch(db_session, context)
    db_session.commit()

    assert context.calls == []
    assert Sale.get(context.sale_id, db_sess=db_session).catalogVersion == context.original_version + 1
    job = db_session.query(BackgroundJob).filter_by(kind=JobKind.publish_catalog, referenceId=context.sale_id).one()
    assert job.state == JobState.ready
    assert job.generation >= 2
    assert "catalog_publish_failed" in caplog.text
