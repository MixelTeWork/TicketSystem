from __future__ import annotations

from dataclasses import replace

import pytest
from bafser import JsonObj, JsonParseError, PublicError

from services.sales.contracts import CartItemJson, CartJson, OrderIntent, OrderJson, normalize_buyer_email, validate_cart, validate_intent
from sales_inputs import make_cart, make_visitor


@pytest.fixture(autouse=True)
def clean_database() -> None:
    """Public input normalization needs neither a running app nor a database."""
    return None


def payload() -> dict:
    return {
        "buyerEmail": " Buyer@Пример.РФ ",
        "items": [{"clientItemId": "Visitor_1", "typeId": 5, "personName": "  И\u0306ван  ", "personLink": " visitor-link "}],
        "promoCode": "  е\u0308лка-25  ",
    }


def test_cart_preserves_public_items_name_and_normalizes_domain_values():
    cart = validate_cart(CartJson.new(payload()))

    assert cart.buyerEmail == "Buyer@xn--e1afmkfd.xn--p1ai"
    assert cart.items[0].personName == "Йван"
    assert cart.items[0].personLink == "visitor-link"
    assert cart.promoCode == "ёлка-25"
    assert "items" in JsonObj.json(cart) and "cartItems" not in JsonObj.json(cart)
    assert isinstance(JsonObj.items(cart), list)
    with pytest.raises(AttributeError):
        cart.buyerEmail = "other@example.test"
    with pytest.raises(TypeError):
        cart.items.append(make_visitor("another", 5, "Name"))
    with pytest.raises(AttributeError):
        cart.items[0].personName = "Another name"


def test_sensitive_fields_are_absent_from_domain_and_json_repr():
    values = payload()
    values.update(buyerEmail="email-canary@example.test", promoCode="PROMO_CANARY")
    values["items"][0].update(personName="NAME_CANARY", personLink="LINK_CANARY")
    values.update(requestId="98b1c387-cade-4795-8aa8-02a80efee2df", accessToken="f" * 64, quoteHash="a" * 64)
    dto = JsonObj.valid(OrderJson.new(values))
    intent = dto.to_intent()

    for representation in (repr(dto), repr(intent), repr(intent.cart), repr(intent.cart.items[0])):
        assert not any(canary in representation for canary in ("email-canary", "PROMO_CANARY", "NAME_CANARY", "LINK_CANARY", "f" * 64))


@pytest.mark.parametrize("email", [
    "", "a", "a@@example.test", "a@example", "a@-example.test", "a@example-.test", "a@example..test",
    "a@.example.test", ".a@example.test", "a.@example.test", "a..b@example.test", "a b@example.test",
    "Name <a@example.test>", "a@example.test,b@example.test", "a@example.test\r\nBcc: b@example.test",
    "посетитель@example.test", "a" * 65 + "@example.test", "a@" + "b" * 64 + ".test",
])
def test_buyer_email_rejects_ambiguous_or_unsupported_addresses_without_echo(email):
    with pytest.raises(PublicError) as error:
        normalize_buyer_email(email)
    assert str(error.value) == "Некорректные данные заказа"
    assert error.value.code == "invalid_order_input"


def test_email_plus_local_case_and_international_domain_are_supported():
    assert normalize_buyer_email(" Buyer+Tag@EXAMPLE.TEST ") == "Buyer+Tag@example.test"
    assert normalize_buyer_email("buyer@пример.рф") == "buyer@xn--e1afmkfd.xn--p1ai"


@pytest.mark.parametrize("field,value", [
    ("clientItemId", " space"), ("clientItemId", "русский"), ("clientItemId", "a" * 65),
    ("typeId", True), ("typeId", 0), ("typeId", 2**31), ("personName", "  "),
    ("personName", "X" * 257), ("personName", "name\x00canary"), ("personName", "name\u202ecanary"),
    ("personLink", "x\ncanary"), ("personLink", "x" * 257),
])
def test_domain_cart_validation_applies_without_http(field, value):
    item = CartItemJson.new({"clientItemId": "id", "typeId": 1, "personName": "Name", field: value})
    with pytest.raises(PublicError):
        validate_cart(make_cart("buyer@example.test", (item,)))


def test_cart_size_is_configurable_and_duplicate_ids_are_case_sensitive():
    one = make_visitor("id", 1, "Name")
    two = make_visitor("ID", 1, "Name")
    assert len(validate_cart(make_cart("buyer@example.test", (one, two)), 2).items) == 2
    with pytest.raises(PublicError):
        validate_cart(make_cart("buyer@example.test", (one, two)), 1)
    with pytest.raises(PublicError):
        validate_cart(make_cart("buyer@example.test", (one, one)))
    with pytest.raises(PublicError):
        validate_cart(make_cart("buyer@example.test", ()))


def test_replay_normalization_can_skip_only_the_current_cart_size_limit():
    items = tuple(make_visitor(str(index), 1, "Name") for index in range(21))
    cart = make_cart(" buyer@EXAMPLE.TEST ", items)
    assert len(validate_cart(cart, None).items) == 21
    with pytest.raises(PublicError):
        validate_cart(cart, 20)
    for invalid in (make_cart(cart.buyerEmail, ()), make_cart(cart.buyerEmail, (make_visitor("0", True, "Name"),)),
                    make_cart("invalid", items), make_cart(cart.buyerEmail, (items[0], items[0]))):
        with pytest.raises(PublicError):
            validate_cart(invalid, None)


@pytest.mark.parametrize("change", [
    {"unknown": "canary"}, {"cartItems": []}, {"items": []}, {"items": [{"clientItemId": "1", "typeId": True, "personName": "name"}]},
    {"items": [{"clientItemId": "1", "typeId": 1, "personName": "name", "unknown": "canary"}]},
])
def test_http_dto_rejects_unknown_nested_and_internal_alias_fields(change):
    values = {**payload(), **change}
    with pytest.raises(JsonParseError):
        JsonObj.valid(CartJson.new(values))


@pytest.mark.parametrize("field,value", [
    ("requestId", "98B1C387-CADE-4795-8AA8-02A80EFEE2DF"),
    ("requestId", "98b1c387cade47958aa802a80efee2df"), ("requestId", "invalid"),
    ("accessToken", "F" * 64), ("accessToken", "f" * 63), ("quoteHash", "g" * 64),
])
def test_intent_requires_canonical_uuid_and_exact_opaque_secrets(field, value):
    intent = OrderIntent(make_cart("buyer@example.test", (make_visitor("id", 1, "Name"),)),
                         "98b1c387-cade-4795-8aa8-02a80efee2df", "f" * 64, "a" * 64)
    with pytest.raises(PublicError):
        validate_intent(replace(intent, **{field: value}))


def test_order_json_defaults_optional_fields_and_returns_normalized_intent():
    values = {"buyerEmail": "buyer@example.test", "items": [{"clientItemId": "one", "typeId": 3, "personName": " Name "}],
              "requestId": "98b1c387-cade-4795-8aa8-02a80efee2df", "accessToken": "f" * 64, "quoteHash": "a" * 64}
    intent = JsonObj.valid(OrderJson.new(values)).to_intent()
    assert intent.cart.items[0].personLink == ""
    assert intent.cart.items[0].personName == "Name"
    assert intent.cart.promoCode == ""


def test_public_api_documentation_uses_the_external_items_field():
    from bafser.doc_api import type_to_json
    for schema in (CartJson, OrderJson):
        rendered = type_to_json(schema, {}, toplvl=True)
        assert "items" in rendered
        assert "cartItems" not in rendered
        assert "promoCode?" in rendered


@pytest.mark.parametrize("rate_name", ["quote_rate", "order_rate", "status_rate"])
@pytest.mark.parametrize("value", [0, True, 2**31 - 1, 2**31])
def test_sales_config_rejects_rates_outside_saturating_counter_bounds(rate_name, value):
    from services.sales.config import SalesConfig

    with pytest.raises(ValueError):
        SalesConfig(**{rate_name: value})


def test_sales_config_accepts_the_maximum_rate_without_overflow():
    from services.sales.config import SalesConfig

    config = SalesConfig(quote_rate=2**31 - 2, order_rate=2**31 - 2, status_rate=2**31 - 2)
    assert config.quote_rate == 2**31 - 2


@pytest.mark.parametrize("origin", ["https://example.test:abc", "https://example.test:65536", "https://example.test:0", "https://example.test:"])
def test_sales_config_rejects_invalid_origin_ports(origin):
    from services.sales.config import SalesConfig

    with pytest.raises(ValueError):
        SalesConfig(public_origin=origin)


def test_sales_config_accepts_explicit_https_port():
    from services.sales.config import SalesConfig

    assert SalesConfig(public_origin="https://example.test:8443").public_origin == "https://example.test:8443"


@pytest.mark.parametrize("origin", ["https://example.test:443", "https://example.test:08443", "https://пример.рф"])
def test_sales_config_rejects_noncanonical_browser_origins(origin):
    from services.sales.config import SalesConfig

    with pytest.raises(ValueError, match="canonical ASCII HTTPS origin"):
        SalesConfig(public_origin=origin)


def test_sales_config_accepts_canonical_punycode_origin():
    from services.sales.config import SalesConfig

    origin = "https://xn--e1afmkfd.xn--p1ai"
    assert SalesConfig(public_origin=origin).public_origin == origin


@pytest.mark.parametrize("origin", [
    "https://[0:0:0:0:0:0:0:1]", "https://127.000.000.001", "https://%65xample.test", "https://127.1",
    "https://0x7f000001", "https://2130706433", "https://foo.1", "https://example\\test", "https://exa\x00mple.test",
])
def test_sales_config_rejects_rewritten_or_invalid_origin_hosts(origin):
    from services.sales.config import SalesConfig

    with pytest.raises(ValueError):
        SalesConfig(public_origin=origin)


@pytest.mark.parametrize("origin", [
    "https://[::1]", "https://[2001:db8::1]:8443", "https://127.0.0.1", "https://localhost",
    "https://example.test", "https://example.test.", "https://xn--e1afmkfd.xn--p1ai",
])
def test_sales_config_accepts_plain_dns_and_canonical_ip_origin_hosts(origin):
    from services.sales.config import SalesConfig

    assert SalesConfig(public_origin=origin).public_origin == origin
