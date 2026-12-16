from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.user import User


@pytest.fixture
def expiry_event(db_session: Session, admin: User) -> Event:
    from data.event import Event

    return Event.new(admin, "Promo expiry", date(2026, 11, 20))


@pytest.mark.parametrize("expiry", [
    datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=3))),
    datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-3))),
    datetime(999, 12, 31, 23, 59, 59),
    datetime(1000, 1, 1, tzinfo=timezone(timedelta(minutes=1))),
    datetime(9999, 12, 31, 21, tzinfo=timezone.utc),
    datetime(9999, 12, 31, 23, 59, 59),
])
def test_promo_domain_rejects_expiry_without_staging_terms_alias_or_audit_changes(
    db_session: Session, admin: User, expiry_event: Event, expiry: datetime,
):
    from bafser import Log, PublicError

    from data.event import Event
    from data.sales.promo import PromoCode, PromoCodeAlias

    Event.get(expiry_event.id, for_update=True, db_sess=db_session)
    before_logs = db_session.query(Log).count()
    with pytest.raises(PublicError) as error:
        PromoCode.add(admin, expiry_event, "Original", "percent", 20, 4, expiry)
    assert error.value.status == 400
    assert db_session.query(PromoCode).count() == 0
    assert db_session.query(PromoCodeAlias).count() == 0
    assert db_session.query(Log).count() == before_logs

    promo = PromoCode.add(admin, expiry_event, "Original", "percent", 20, 4, datetime(2026, 11, 21))
    db_session.commit()
    Event.get(expiry_event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    original = promo.get_dict(promo.usage(expiry_event))
    before_logs = db_session.query(Log).count()
    with pytest.raises(PublicError) as error:
        promo.update(admin, expiry_event, "Rejected", "fixed", 30, 8, expiry, False, expected_version=promo.version)
    assert error.value.status == 400
    assert promo.get_dict(promo.usage(expiry_event)) == original
    assert db_session.query(Log).count() == before_logs
    db_session.commit()

    Event.get(expiry_event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    assert promo.get_dict(promo.usage(expiry_event)) == original
    aliases = db_session.query(PromoCodeAlias).filter_by(promoCodeId=promo.id).all()
    assert [alias.normalizedCode for alias in aliases] == ["original"]


@pytest.mark.parametrize("expiry,normalized", [
    (datetime(1000, 1, 1), datetime(1000, 1, 1)),
    (datetime(9999, 12, 31, 20, 59, 59, 999999), datetime(9999, 12, 31, 20, 59, 59)),
    (datetime(2026, 11, 21, 12, 0, 0, 999999), datetime(2026, 11, 21, 12)),
])
def test_promo_domain_preserves_naive_utc_and_persists_whole_seconds(
    db_session: Session, admin: User, expiry_event: Event, expiry: datetime, normalized: datetime,
):
    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(expiry_event.id, for_update=True, db_sess=db_session)
    promo = PromoCode.add(admin, expiry_event, "Original", "percent", 20, 4, expiry)
    assert promo.expiresAt == normalized
    db_session.commit()
    db_session.refresh(promo)
    assert promo.expiresAt == normalized

    Event.get(expiry_event.id, for_update=True, db_sess=db_session)
    PromoCode.get(promo.id, for_update=True, db_sess=db_session)
    promo.update(admin, expiry_event, "Original", "percent", 20, 4, datetime(2026, 11, 22), False, expected_version=promo.version)
    promo.update(admin, expiry_event, "Original", "percent", 20, 4, expiry, True, expected_version=promo.version)
    assert promo.expiresAt == normalized
    db_session.commit()
    db_session.refresh(promo)
    assert promo.expiresAt == normalized
