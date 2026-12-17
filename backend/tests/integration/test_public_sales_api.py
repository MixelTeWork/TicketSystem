from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from factories import single_day_variant
from sqlalchemy import select

from data.rate_limit import RateLimitBucket
from services.sales.config import SalesConfig
from services.sales.http import SalesRateLimitError, check_sales_rate_limit

ORIGIN = "https://tickets.example.test"
SALE_KEY = "a" * 32
PREFIX = "/api/public/sales/v1"
TOKEN = "b" * 64


@pytest.fixture
def sales_config(app, monkeypatch, tmp_path):
    config = SalesConfig(enabled=True, seller_id=1, public_origin=ORIGIN, catalog_dir=tmp_path / "public", private_dir=tmp_path / "private")
    monkeypatch.setitem(app.config, "SALES_CONFIG", config)
    return config


def cart_payload():
    return {"buyerEmail": "email-canary@example.test", "items": [{"clientItemId": "one", "typeId": 1, "personName": "NAME_CANARY"}]}


def fake_quote():
    return {"items": [{"clientItemId": "one", "typeId": 1, "basePrice": 100, "discountAmount": 0, "finalPrice": 100, "promoApplied": False}],
            "total": 100, "discountedCount": 0, "promoLimited": False, "quoteHash": "a" * 64}


def fake_status():
    return {"orderRef": "98b1c387-cade-4795-8aa8-02a80efee2df", "orderNumber": "000001", "expiresAt": "2026-11-19T15:00:00Z",
            "accessExpiresAt": "2026-11-20T14:40:00Z",
            "total": 100, "currency": "RUB", "reservationState": "held", "paymentState": "not_started", "fulfillmentState": "pending",
            "deliveryState": "pending", "attentionCode": None}


def test_quote_accepts_guest_ignores_invalid_staff_cookie_and_suppresses_personal_logs(client, app, monkeypatch, sales_config):
    from services.sales import orders as sales_commands

    captured = []
    monkeypatch.setattr(sales_commands, "quote_cart", lambda key, cart, **kwargs: captured.append((key, cart)) or fake_quote())
    client.set_cookie("access_token_cookie", "invalid-staff-cookie")
    response = client.post(PREFIX + f"/{SALE_KEY}/quotes", json=cart_payload(), headers={"Origin": ORIGIN})

    assert response.status_code == 200
    assert captured[0][0] == SALE_KEY
    assert captured[0][1].buyerEmail == "email-canary@example.test"
    assert not response.headers.getlist("Set-Cookie")
    assert response.cache_control.private and response.cache_control.no_store
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert "Access-Control-Allow-Credentials" not in response.headers
    import logging
    for logger in (logging.getLogger(), *[item for item in logging.Logger.manager.loggerDict.values() if isinstance(item, logging.Logger)]):
        for handler in logger.handlers:
            handler.flush()
    for path in Path(app.config["TEST_STORAGE_ROOT"]).rglob("*.csv"):
        text = path.read_text(encoding="utf-8")
        assert "email-canary@example.test" not in text
        assert "NAME_CANARY" not in text


@pytest.mark.parametrize("origin", [None, "null", "http://tickets.example.test", ORIGIN + ".evil.test", "https://evil.example.test"])
def test_origin_must_match_the_configured_origin_exactly(client, sales_config, origin):
    headers = {"Origin": origin} if origin is not None else {}
    response = client.post(PREFIX + f"/{SALE_KEY}/quotes", json=cart_payload(), headers=headers)
    assert response.status_code == 403
    assert response.json["code"] == "origin_not_allowed"
    assert "Access-Control-Allow-Origin" not in response.headers
    assert response.cache_control.no_store


def test_public_preflight_has_no_credentials_and_does_not_consume_rate_budget(client, db_session, sales_config):
    response = client.options(PREFIX + f"/{SALE_KEY}/orders", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,authorization",
    })
    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert "Access-Control-Allow-Credentials" not in response.headers
    assert db_session.execute(select(RateLimitBucket)).scalars().all() == []


@pytest.mark.parametrize("method,headers", [("DELETE", "content-type"), ("POST", "x-extra"), ("GET", "authorization")])
def test_public_preflight_rejects_unexpected_methods_or_headers(client, sales_config, method, headers):
    response = client.options(PREFIX + f"/{SALE_KEY}/orders", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": method, "Access-Control-Request-Headers": headers,
    })
    assert response.status_code == 403


def test_order_endpoint_does_not_block_idempotent_domain_replay_when_sales_are_closed(client, app, monkeypatch, sales_config):
    from services.sales import orders as sales_commands

    monkeypatch.setitem(app.config, "SALES_CONFIG", replace(sales_config, enabled=False))
    captured = []
    monkeypatch.setattr(sales_commands, "reserve_order_result", lambda key, intent, **kwargs: captured.append(intent)
                        or sales_commands.ReservationResult({**fake_quote(), **fake_status()}, False))
    response = client.post(PREFIX + f"/{SALE_KEY}/orders", json={
        **cart_payload(), "requestId": "98b1c387-cade-4795-8aa8-02a80efee2df", "accessToken": TOKEN, "quoteHash": "a" * 64,
    }, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    assert captured[0].accessToken == TOKEN
    assert TOKEN not in response.get_data(as_text=True)
    assert "email-canary" not in response.get_data(as_text=True)


def test_staging_email_is_checked_at_quote_and_before_new_reservations(client, app, monkeypatch, real_public_sale):
    sale_key, variant, _config = real_public_sale
    address = "email-canary@example.test"
    monkeypatch.setitem(app.config, "STAGE_BUYER_EMAIL", address)
    headers = {"Origin": ORIGIN}
    cart = {"buyerEmail": "email-canary@EXAMPLE.TEST", "items": [{**cart_payload()["items"][0], "typeId": variant}]}
    url = f"{PREFIX}/{sale_key}"
    refused = client.post(url + "/quotes", json={**cart, "buyerEmail": "another@example.test"}, headers=headers)
    assert refused.status_code == 400 and refused.json["code"] == "stage_buyer_email_required"
    quote = client.post(url + "/quotes", json=cart, headers=headers)
    assert quote.status_code == 200
    intent = {**cart, "requestId": str(uuid4()), "accessToken": TOKEN, "quoteHash": quote.json["quoteHash"]}
    monkeypatch.setitem(app.config, "STAGE_BUYER_EMAIL", "another@example.test")
    refused = client.post(url + "/orders", json=intent, headers=headers)
    assert refused.status_code == 400 and refused.json["code"] == "stage_buyer_email_required"
    monkeypatch.setitem(app.config, "STAGE_BUYER_EMAIL", address)
    order = client.post(url + "/orders", json=intent, headers=headers)
    assert order.status_code == 201
    monkeypatch.setitem(app.config, "STAGE_BUYER_EMAIL", "another@example.test")
    replay = client.post(url + "/orders", json=intent, headers=headers)
    assert replay.status_code == 200 and replay.json == order.json


@pytest.mark.parametrize("authorization", [None, "Basic " + TOKEN, "Bearer " + TOKEN[:-1], "Bearer " + TOKEN + "x"])
def test_status_requires_a_bearer_secret_header(client, sales_config, authorization):
    headers = {"Origin": ORIGIN}
    if authorization is not None:
        headers["Authorization"] = authorization
    response = client.get(PREFIX + "/orders/98b1c387-cade-4795-8aa8-02a80efee2df", headers=headers)
    assert response.status_code == 404
    assert response.json["code"] == "order_not_found"


def test_status_passes_bearer_secret_only_to_domain_and_does_not_renew_staff_cookie(client, monkeypatch, sales_config):
    from services.sales import orders as sales_commands

    captured = []
    monkeypatch.setattr(sales_commands, "get_order_status", lambda ref, token, **kwargs: captured.append((ref, token)) or fake_status())
    client.set_cookie("access_token_cookie", "invalid-staff-cookie")
    response = client.get(PREFIX + "/orders/98b1c387-cade-4795-8aa8-02a80efee2df", headers={"Origin": ORIGIN, "Authorization": "Bearer " + TOKEN})
    assert response.status_code == 200
    assert captured[0][1] == TOKEN
    assert not response.headers.getlist("Set-Cookie")
    assert TOKEN not in response.get_data(as_text=True)


@pytest.mark.parametrize("origin", ["null", "https://evil.example.test"])
def test_status_rejects_a_present_unapproved_origin_even_with_bearer(client, sales_config, origin):
    response = client.get(PREFIX + "/orders/98b1c387-cade-4795-8aa8-02a80efee2df",
                          headers={"Origin": origin, "Authorization": "Bearer " + TOKEN})
    assert response.status_code == 403
    assert response.json["code"] == "origin_not_allowed"
    assert "Access-Control-Allow-Origin" not in response.headers


def test_status_without_origin_still_requires_a_bearer_secret(client, sales_config):
    response = client.get(PREFIX + "/orders/98b1c387-cade-4795-8aa8-02a80efee2df")
    assert response.status_code == 404
    assert response.json["code"] == "order_not_found"


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
@pytest.mark.parametrize("suffix", ["quotes", "orders"])
def test_public_post_rejects_non_json_with_415(client, sales_config, content_type, suffix):
    response = client.post(PREFIX + f"/{SALE_KEY}/{suffix}", data="buyerEmail=buyer@example.test",
                           content_type=content_type, headers={"Origin": ORIGIN})
    assert response.status_code == 415
    assert response.cache_control.no_store


@pytest.mark.parametrize("suffix", ["quotes", "orders"])
def test_public_post_rejects_malformed_json_with_400(client, sales_config, suffix):
    response = client.post(PREFIX + f"/{SALE_KEY}/{suffix}", data='{"buyerEmail":',
                           content_type="application/json", headers={"Origin": ORIGIN})
    assert response.status_code == 400
    assert response.cache_control.no_store


@pytest.fixture
def real_public_sale(app, db_session, admin, user_factory, monkeypatch, sales_config):
    from data import Roles
    from data.event import Event
    from data.sales.sale import Sale

    seller = user_factory("public-http-seller", "Seller", Roles.owner)
    event = Event.new(admin, "Public HTTP replay", date(2026, 12, 1))
    Event.get(event.id, for_update=True, db_sess=db_session)
    sale = Sale.configure(admin, event, seller)
    variant = single_day_variant(admin, event, "Standard", 100, datetime(2026, 11, 19), quantity=20)
    variant.onlineSaleEnabled = True
    sale.enabled = True
    key, type_id = sale.publicKey, variant.id
    config = replace(sales_config, seller_id=seller.id)
    monkeypatch.setitem(app.config, "SALES_CONFIG", config)
    db_session.commit()
    return key, type_id, config


def test_real_http_replay_survives_lower_cart_limit_and_incomplete_disabled_config(
    client, app, db_session, monkeypatch, real_public_sale,
):
    from data.sales.order import Order
    from data.sales.order import OrderItem

    key, type_id, config = real_public_sale
    cart = {"buyerEmail": "buyer@example.test", "items": [
        {"clientItemId": "first", "typeId": type_id, "personName": "First"},
        {"clientItemId": "second", "typeId": type_id, "personName": "Second"},
    ]}
    headers = {"Origin": ORIGIN}
    quote = client.post(PREFIX + f"/{key}/quotes", json=cart, headers=headers)
    assert quote.status_code == 200
    intent = {**cart, "requestId": str(uuid4()), "accessToken": TOKEN, "quoteHash": quote.json["quoteHash"]}
    created = client.post(PREFIX + f"/{key}/orders", json=intent, headers=headers)
    assert created.status_code == 201

    monkeypatch.setitem(app.config, "SALES_CONFIG", replace(config, max_tickets=1))
    replay = client.post(PREFIX + f"/{key}/orders", json=intent, headers=headers)
    assert replay.status_code == 200 and replay.json == created.json
    new_order = client.post(PREFIX + f"/{key}/orders", json={**intent, "requestId": str(uuid4())}, headers=headers)
    assert new_order.status_code == 400

    disabled = SalesConfig(enabled=False, public_origin=ORIGIN, max_tickets=1)
    monkeypatch.setitem(app.config, "SALES_CONFIG", disabled)
    replay_disabled = client.post(PREFIX + f"/{key}/orders", json=intent, headers=headers)
    assert replay_disabled.status_code == 200 and replay_disabled.json == created.json
    status_path = PREFIX + "/orders/" + created.json["orderRef"]
    status = client.get(status_path, headers={"Authorization": "Bearer " + TOKEN})
    assert status.status_code == 200
    assert status.json["orderRef"] == created.json["orderRef"]
    assert "Access-Control-Allow-Origin" not in status.headers
    assert not status.headers.getlist("Set-Cookie")
    assert client.get(status_path, headers={"Authorization": "Bearer " + "c" * 64}).status_code == 404
    assert client.post(PREFIX + f"/{key}/orders", json={**intent, "accessToken": "c" * 64}, headers=headers).status_code == 404
    assert client.post(PREFIX + f"/{key}/orders", json={**intent, "buyerEmail": "other@example.test"}, headers=headers).status_code == 409
    db_session.expire_all()
    assert Order.query(db_sess=db_session).count() == 1
    assert OrderItem.query(db_sess=db_session).count() == 2


@pytest.mark.parametrize("changes", [{"unknown-key-canary": TOKEN}, {"buyerEmail": "bad\r\nBcc: x@example.test"}, {"items": []},
                                     {"items": [{"clientItemId": "one", "typeId": 1, "personName": "x", TOKEN: "secret"}]}])
def test_invalid_inputs_do_not_echo_unknown_fields_or_personal_values(client, sales_config, changes):
    response = client.post(PREFIX + f"/{SALE_KEY}/quotes", json={**cart_payload(), **changes}, headers={"Origin": ORIGIN})
    assert response.status_code == 400
    assert response.json == {"msg": "Некорректные данные заказа", "code": "invalid_order_input"}
    assert TOKEN not in response.get_data(as_text=True)
    assert "email-canary" not in response.get_data(as_text=True)


def test_body_limit_remains_413_and_is_enforced_before_rate_database_access(client, db_session, sales_config):
    response = client.post(PREFIX + f"/{SALE_KEY}/quotes", data=b"x" * (64 * 1024 + 1), headers={"Origin": ORIGIN}, content_type="application/json")
    assert response.status_code == 413
    assert db_session.execute(select(RateLimitBucket)).scalars().all() == []


def test_deep_json_returns_safe_input_error_instead_of_server_error(client, sales_config):
    payload = '{"unknown":' + "[" * 1200 + "0" + "]" * 1200 + "}"
    response = client.post(PREFIX + f"/{SALE_KEY}/quotes", data=payload, content_type="application/json", headers={"Origin": ORIGIN})
    assert response.status_code == 400
    assert response.json == {"msg": "Некорректные данные заказа", "code": "invalid_order_input"}


def test_rate_limiter_uses_shared_database_and_stable_utc_windows_without_raw_ip(app, db_session):
    moment = datetime(2026, 11, 19, 15, 0, 15)
    with app.test_request_context(environ_base={"REMOTE_ADDR": "192.0.2.24"}):
        check_sales_rate_limit("quotes", 1, now=moment)
        with pytest.raises(SalesRateLimitError) as error:
            check_sales_rate_limit("quotes", 1, now=moment.replace(tzinfo=timezone.utc))
        assert error.value.retry_after == 45
        check_sales_rate_limit("orders", 1, now=moment)
        check_sales_rate_limit("quotes", 1, now=moment + timedelta(minutes=1))
    rows = db_session.execute(select(RateLimitBucket)).scalars().all()
    assert len(rows) == 3
    assert sorted(row.count for row in rows) == [1, 1, 2]
    assert all(isinstance(row.bucketKey, bytes) and len(row.bucketKey) == 32 for row in rows)
    assert all(b"192.0.2.24" not in row.bucketKey for row in rows)


def test_rate_response_sets_retry_after_and_cannot_be_bypassed_by_forwarded_for(client, app, monkeypatch, sales_config):
    from services.sales import orders as sales_commands

    monkeypatch.setitem(app.config, "SALES_CONFIG", replace(sales_config, quote_rate=1))
    monkeypatch.setattr(sales_commands, "quote_cart", lambda *args, **kwargs: fake_quote())
    first = client.post(PREFIX + f"/{SALE_KEY}/quotes", json=cart_payload(), headers={"Origin": ORIGIN, "X-Forwarded-For": "192.0.2.1"})
    second = client.post(PREFIX + f"/{SALE_KEY}/quotes", json=cart_payload(), headers={"Origin": ORIGIN, "X-Forwarded-For": "192.0.2.2"})
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json["code"] == "rate_limit_exceeded"
    assert 1 <= int(second.headers["Retry-After"]) <= 60
    assert second.headers["Access-Control-Allow-Origin"] == ORIGIN
