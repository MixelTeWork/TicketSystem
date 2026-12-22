from datetime import date

from bafser import PublicError
import pytest


@pytest.fixture
def promo_event(admin):
    from data.event import Event

    return Event.new(admin, "Promo terms", date(2026, 12, 1))


def test_perpetual_promo_can_be_created_and_updated_over_http(logged_in_admin, promo_event):
    client = logged_in_admin
    url = f"/api/events/{promo_event.id}/promo_codes"
    terms = {"code": "PERPETUAL", "kind": "fixed", "value": 30, "maxUses": 10, "expiresAt": None}
    created = client.post(url, json=terms)
    assert created.status_code == 200
    assert created.json["expiresAt"] is None and created.json["usage"]["remaining"] == 10
    changed = client.post(f"{url}/{created.json['id']}", json={**terms, "maxUses": 12, "enabled": True, "version": 1})
    assert changed.status_code == 200 and changed.json["expiresAt"] is None
    assert client.get(url).json == [changed.json]


@pytest.mark.parametrize("original,lookalike", [("SALE", "SАLЕ"), ("ПРОМО", "ПР0МО"), ("ЗИМА", "3ИМА")])
def test_visual_claim_prevents_another_promo_but_does_not_accept_an_alternate_code(
    db_session, admin, promo_event, original, lookalike,
):
    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    first = PromoCode.add(admin, promo_event, original, "fixed", 10, 10, None)
    db_session.commit()
    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    assert PromoCode.find_current(promo_event.id, lookalike, db_sess=db_session) is None
    with pytest.raises(PublicError) as rejected:
        PromoCode.add(admin, promo_event, lookalike, "fixed", 10, 10, None)
    assert rejected.value.code == "promo_code_exists"
    db_session.rollback()
    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    first = PromoCode.get(first.id, for_update=True, db_sess=db_session)
    first.update(admin, promo_event, lookalike, "fixed", 10, 10, None, True, expected_version=first.version)
    db_session.commit()
    assert PromoCode.find_current(promo_event.id, original, db_sess=db_session) is None
    assert PromoCode.find_current(promo_event.id, lookalike, db_sess=db_session).id == first.id


def test_historical_visual_claim_stays_reserved_after_a_rename(db_session, admin, promo_event):
    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    first = PromoCode.add(admin, promo_event, "CODE", "fixed", 10, 10, None)
    db_session.commit()
    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    first = PromoCode.get(first.id, for_update=True, db_sess=db_session)
    first.update(admin, promo_event, "NEW", "fixed", 10, 10, None, True, expected_version=first.version)
    db_session.commit()
    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    with pytest.raises(PublicError):
        PromoCode.add(admin, promo_event, "C0DE", "fixed", 10, 10, None)
