from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from factories import single_day_variant

if TYPE_CHECKING:
    from flask.testing import FlaskClient
    from sqlalchemy.orm import Session

    from data.event import Event
    from data.user import User
    from fixture_types import JsonValue, Login, UserFactory


TERMS = {"code": " Original ", "kind": "percent", "value": 20, "maxUses": 4, "expiresAt": "2020-01-01T15:00:00+03:00"}


@pytest.fixture
def promo_event(db_session: Session, admin: User) -> Event:
    from data.event import Event

    return Event.new(admin, "Promo API", date(2026, 11, 20))


def test_promo_create_list_rename_disable_and_permanent_alias(logged_in_admin: FlaskClient, promo_event: Event):
    client = logged_in_admin
    url = f"/api/events/{promo_event.id}/promo_codes"
    created = client.post(url, json=TERMS)
    assert created.status_code == 200
    original = created.get_json()
    assert original == {
        "id": original["id"], "eventId": promo_event.id, "code": "Original", "kind": "percent", "value": 20,
        "maxUses": 4, "expiresAt": "2020-01-01T12:00:00+00:00", "enabled": True, "version": 1,
        "usage": {"paid": 0, "held": 0, "remaining": 4},
    }
    changed = client.post(f"{url}/{original['id']}", json={**TERMS, "code": "Renamed", "enabled": False, "version": 1})
    assert changed.status_code == 200
    assert changed.get_json()["version"] == 2 and changed.get_json()["enabled"] is False
    listed = client.get(url)
    assert listed.status_code == 200 and listed.get_json() == [changed.get_json()]
    assert listed.cache_control.private and listed.cache_control.no_store
    duplicate = client.post(url, json={**TERMS, "code": "oRIGINAL"})
    assert duplicate.status_code == 409 and duplicate.get_json()["code"] == "promo_code_exists"
    repeated = client.post(f"{url}/{original['id']}", json={**TERMS, "code": "Renamed", "enabled": False, "version": 1})
    assert repeated.status_code == 200 and repeated.get_json() == changed.get_json()


@pytest.mark.parametrize("role_name,grant,allowed", [
    ("manager", True, True), ("manager", False, False), ("clerk", True, False),
    ("owner", True, False), ("usher", True, False),
])
def test_promo_routes_require_manager_and_event_grant(
    db_session: Session, admin: User, promo_event: Event, user_factory: UserFactory, login: Login,
    role_name: str, grant: bool, allowed: bool,
):
    from data import Roles
    from data.event import Event
    from data.sales.promo import PromoCode

    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    promo = PromoCode.add(admin, promo_event, "Existing", "fixed", 10, 3, datetime(2026, 11, 21))
    db_session.commit()
    actor = user_factory("promo-actor", "Promo actor", getattr(Roles, role_name))
    if grant:
        actor.add_access(promo_event.id, admin)
    client = login(actor.login)
    url = f"/api/events/{promo_event.id}/promo_codes"
    responses = [
        client.get(url), client.post(url, json=TERMS),
        client.post(f"{url}/{promo.id}", json={**TERMS, "code": "Changed-existing", "enabled": False, "version": 1}),
    ]
    assert [response.status_code for response in responses] == ([200] * 3 if allowed else [403] * 3)


@pytest.mark.parametrize("field,value", [
    ("expiresAt", "2026-11-21T12:00:00"), ("expiresAt", "invalid"), ("value", 101),
    ("value", True), ("maxUses", -1), ("maxUses", 1.5), ("code", "BAD SPACE"),
    ("version", 9), ("eventId", 1), ("usage", {}), ("enabled", False),
])
def test_promo_create_rejects_invalid_and_server_owned_fields(
    logged_in_admin: FlaskClient, promo_event: Event, field: str, value: JsonValue,
):
    url = f"/api/events/{promo_event.id}/promo_codes"
    response = logged_in_admin.post(url, json={**TERMS, field: value})
    assert response.status_code == 400
    assert logged_in_admin.get(url).get_json() == []


def test_promo_update_cannot_reach_another_event(
    db_session: Session, admin: User, logged_in_admin: FlaskClient, promo_event: Event,
):
    from data.event import Event

    other = Event.new(admin, "Other promo event", date(2026, 11, 21))
    response = logged_in_admin.post(f"/api/events/{promo_event.id}/promo_codes", json=TERMS)
    promo_id = response.get_json()["id"]
    changed = logged_in_admin.post(f"/api/events/{other.id}/promo_codes/{promo_id}", json={**TERMS, "enabled": False, "version": 1})
    assert changed.status_code == 404
    assert logged_in_admin.get(f"/api/events/{promo_event.id}/promo_codes").get_json() == [response.get_json()]


def test_promo_usage_keeps_paid_and_unknown_holds_and_rejects_lower_limit(
    db_session: Session, admin: User, logged_in_admin: FlaskClient, promo_event: Event,
):
    from data.event import Event
    from data.sales.order import Order
    from data.sales.order import OrderItem
    from data.sales.promo import PromoCode
    from data.sales.sale import Sale
    from data.sales.states import PaymentState, ReservationState

    Event.get(promo_event.id, for_update=True, db_sess=db_session)
    variant = single_day_variant(admin, promo_event, "Promo variant", 100, datetime(2026, 11, 19))
    promo = PromoCode.add(admin, promo_event, "Original", "percent", 20, 4, datetime(2020, 1, 1, 12))
    PromoCode.add(admin, promo_event, "Other", "fixed", 10, 8, None)
    sale = Sale(eventId=promo_event.id, sellerId=admin.id, publicKey="promo-api", createdAt=datetime(2026, 11, 19))
    db_session.add(sale)
    db_session.flush()
    now = datetime(2026, 11, 19)
    for state, reservation, paid_at in [
        (PaymentState.manual_review, ReservationState.consumed, now),
        (PaymentState.unknown, ReservationState.held, None),
        (PaymentState.closed, ReservationState.released, None),
    ]:
        order = Order(
            saleId=sale.id, publicRef=str(uuid4()), requestId=str(uuid4()), requestHash="1" * 64, accessTokenHash=b"2" * 32,
            buyerEmail="private@example.test", total=80, createdAt=now, expiresAt=now + timedelta(minutes=20),
            accessExpiresAt=now + timedelta(days=1), paymentState=state, reservationState=reservation, paidAt=paid_at,
        )
        db_session.add(order)
        db_session.flush()
        db_session.add(OrderItem(
            orderId=order.id, position=1, clientItemId="item", typeId=variant.id, typeName=variant.name,
            eventDate=promo_event.date, dayOffsets=[0], personName="Private", personLink="", basePrice=100,
            discountAmount=20, finalPrice=80, promoCodeId=promo.id, promoCode=promo.code, promoKind=promo.kind,
            promoValue=promo.value, promoVersion=promo.version,
        ))
    db_session.commit()
    url = f"/api/events/{promo_event.id}/promo_codes"
    listed = logged_in_admin.get(url)
    assert listed.status_code == 200
    assert listed.get_json()[0]["usage"] == {"paid": 1, "held": 1, "remaining": 2}
    assert listed.get_json()[1]["usage"] == {"paid": 0, "held": 0, "remaining": 8}
    reduced = logged_in_admin.post(f"{url}/{promo.id}", json={**TERMS, "maxUses": 1, "enabled": True, "version": 1})
    assert reduced.status_code == 409 and reduced.get_json()["code"] == "promo_limit_in_use"
    assert logged_in_admin.get(url).get_json() == listed.get_json()
    raised = logged_in_admin.post(f"{url}/{promo.id}", json={**TERMS, "maxUses": 7, "enabled": True, "version": 1})
    assert raised.status_code == 200 and raised.get_json()["usage"] == {"paid": 1, "held": 1, "remaining": 5}


def test_stale_promo_editor_cannot_reenable_a_disabled_discount(logged_in_admin: FlaskClient, promo_event: Event):
    client = logged_in_admin
    url = f"/api/events/{promo_event.id}/promo_codes"
    original = client.post(url, json=TERMS).get_json()
    path = f"{url}/{original['id']}"
    disabled = client.post(path, json={**TERMS, "enabled": False, "version": original["version"]})
    assert disabled.status_code == 200
    stale = {**TERMS, "enabled": True, "maxUses": 100}
    assert client.post(path, json=stale).status_code == 400
    conflict = client.post(path, json={**stale, "version": original["version"]})
    assert conflict.status_code == 409 and conflict.get_json()["code"] == "promo_outdated"
    assert client.get(url).get_json() == [disabled.get_json()]
    updated = client.post(path, json={**stale, "version": disabled.get_json()["version"]})
    assert updated.status_code == 200 and updated.get_json()["maxUses"] == 100


def test_zero_promo_limit_means_exhausted(logged_in_admin: FlaskClient, promo_event: Event):
    created = logged_in_admin.post(f"/api/events/{promo_event.id}/promo_codes", json={**TERMS, "maxUses": 0})
    assert created.status_code == 200 and created.get_json()["usage"]["remaining"] == 0


@pytest.mark.parametrize("expiry", [
    "2026-11-21T12:00:00Z", "2026-11-21T12:00:00+00:00",
    "2026-11-21T15:00:00+03:00", "2026-11-21T08:00:00-04:00",
])
def test_promo_accepts_utc_z_and_explicit_offsets_on_create_and_update(
    logged_in_admin: FlaskClient, promo_event: Event, expiry: str,
):
    url = f"/api/events/{promo_event.id}/promo_codes"
    terms = {**TERMS, "expiresAt": expiry}
    created = logged_in_admin.post(url, json=terms)
    assert created.status_code == 200
    assert created.get_json()["expiresAt"] == "2026-11-21T12:00:00+00:00"
    updated = logged_in_admin.post(f"{url}/{created.get_json()['id']}", json={**terms, "enabled": False, "version": 1})
    assert updated.status_code == 200
    assert updated.get_json()["expiresAt"] == created.get_json()["expiresAt"]


@pytest.mark.parametrize("expiry", [
    "0001-01-01T00:00:00+03:00", "9999-12-31T23:59:59-03:00",
    "0999-12-31T23:59:59Z", "1000-01-01T00:00:00+00:01",
    "9999-12-31T21:00:00Z", "9999-12-31T23:59:59.999999+00:00",
    "2026-11-21T12:00:00", "invalid",
])
def test_promo_rejects_invalid_expiry_without_changing_terms_or_claiming_alias(
    logged_in_admin: FlaskClient, promo_event: Event, expiry: str,
):
    client = logged_in_admin
    url = f"/api/events/{promo_event.id}/promo_codes"
    rejected = client.post(url, json={**TERMS, "expiresAt": expiry})
    assert rejected.status_code == 400
    assert client.get(url).get_json() == []

    created = client.post(url, json=TERMS)
    assert created.status_code == 200
    original = created.get_json()
    rejected_update = client.post(f"{url}/{original['id']}", json={
        **TERMS, "code": "Rejected", "value": 30, "expiresAt": expiry, "enabled": False, "version": 1,
    })
    assert rejected_update.status_code == 400
    assert client.get(url).get_json() == [original]
    assert client.post(url, json={**TERMS, "code": "ORIGINAL"}).status_code == 409
    assert client.post(url, json={**TERMS, "code": "Rejected"}).status_code == 200


@pytest.mark.parametrize("expiry,normalized", [
    ("1000-01-01T00:00:00Z", "1000-01-01T00:00:00+00:00"),
    ("1000-01-01T03:00:00+03:00", "1000-01-01T00:00:00+00:00"),
    ("0999-12-31T21:00:00-03:00", "1000-01-01T00:00:00+00:00"),
    ("9999-12-31T20:59:59.999999Z", "9999-12-31T20:59:59+00:00"),
    ("9999-12-31T23:59:59.999999+03:00", "9999-12-31T20:59:59+00:00"),
    ("2026-11-21T15:00:00.999999+03:00", "2026-11-21T12:00:00+00:00"),
])
def test_promo_normalizes_portable_utc_expiry_to_seconds_on_create_and_update(
    logged_in_admin: FlaskClient, promo_event: Event, expiry: str, normalized: str,
):
    client = logged_in_admin
    url = f"/api/events/{promo_event.id}/promo_codes"
    terms = {**TERMS, "expiresAt": expiry}
    created = client.post(url, json=terms)
    assert created.status_code == 200
    assert created.get_json()["expiresAt"] == normalized
    assert client.get(url).get_json() == [created.get_json()]
    updated = client.post(f"{url}/{created.get_json()['id']}", json={**terms, "enabled": False, "version": 1})
    assert updated.status_code == 200
    assert updated.get_json()["expiresAt"] == normalized
    assert client.get(url).get_json() == [updated.get_json()]
