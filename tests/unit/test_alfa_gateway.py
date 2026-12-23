from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta
from email.message import Message
from http.client import HTTPException
from io import BytesIO
import json
import ssl
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import HTTPSHandler, OpenerDirector, ProxyHandler, Request

import pytest

from integrations.alfa import AlfaConfig, AlfaGateway, AlfaReceiptProfile
from services.sales.gateway import BasketItem, GatewayError, GatewayState, PaymentLookup, RegistrationIntent

MERCHANT_ID = "a" * 32
BANK_ID = "58c4f76e-c68e-4bd9-a88c-665ed1cd12b4"
FORM_URL = f"https://alfa.rbsuat.com/payment/merchants/example/payment_ru.html?mdOrder={BANK_ID}&language=ru"
NOW = datetime(2026, 11, 20, 10)


class BankResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
        self.body = body
        self.status = status
        self.headers = Message()
        for key, value in (headers if headers is not None else {"Content-Type": "application/json; charset=utf-8"}).items():
            self.headers[key] = value
        self.read_sizes: list[int] = []
        self.closed = False

    def getcode(self) -> int:
        return self.status

    def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        return self.body[:size]

    def __enter__(self) -> BankResponse:
        return self

    def __exit__(self, *args) -> None:
        self.closed = True


class BankOpener(OpenerDirector):
    def __init__(self, replies: list[BankResponse | Exception]):
        super().__init__()
        self.replies = replies
        self.requests: list[tuple[Request, float]] = []

    def open(self, fullurl, data=None, timeout=None):
        assert isinstance(fullurl, Request) and data is None and isinstance(timeout, (int, float))
        self.requests.append((fullurl, timeout))
        assert self.replies, "Unexpected extra HTTP call"
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def response(data: object, **kwargs) -> BankResponse:
    return BankResponse(json.dumps(data).encode("utf-8"), **kwargs)


@pytest.fixture
def config() -> AlfaConfig:
    return AlfaConfig(
        api_base="https://alfa.rbsuat.com/payment/rest", user_name="r-test-api", password="credential-must-not-leak",
        public_origin="https://event.example", return_url="https://event.example/tickets/result",
        fail_url="https://event.example/tickets/result?failed=1", payment_origins=("https://alfa.rbsuat.com",),
        expiration_timezone="UTC", receipt=AlfaReceiptProfile(0, 0, 4, 4), registration_enabled=True,
    )


@pytest.fixture
def intent() -> RegistrationIntent:
    return RegistrationIntent(
        MERCHANT_ID, 10_000, "RUB", NOW, NOW + timedelta(minutes=20), "private-buyer@example.test",
        (BasketItem("1", "101", "Билет Standard 2026-12-01", 7_500), BasketItem("2", "102", "Билет Other 2026-12-01", 2_500)),
        "98b1c387-cade-4795-8aa8-02a80efee2df",
    )


def lookup(bank_id: str | None = BANK_ID) -> PaymentLookup:
    return PaymentLookup(MERCHANT_ID, bank_id, 10_000, "RUB")


def status_body(**changes) -> dict[str, object]:
    return {
        "errorCode": "0", "orderNumber": MERCHANT_ID, "orderStatus": 2, "actionCode": 0,
        "amount": 10_000, "currency": "810", "attributes": [{"name": "mdOrder", "value": BANK_ID}],
        "paymentAmountInfo": {"paymentState": "DEPOSITED", "depositedAmount": 10_000, "refundedAmount": 0},
        **changes,
    }


def assert_safe_error(error: pytest.ExceptionInfo[GatewayError], code: str, marker: str = "credential-must-not-leak") -> None:
    assert error.value.code == code and str(error.value) == code
    assert marker not in "".join(traceback.format_exception(error.type, error.value, error.tb))


def test_registration_sends_final_basket_and_absolute_expiry_once(config: AlfaConfig, intent: RegistrationIntent):
    reply = response({"orderId": BANK_ID, "formUrl": FORM_URL})
    opener = BankOpener([reply])
    gateway = AlfaGateway(config, opener=opener)
    result = gateway.register(intent)
    assert result.merchant_order_id == MERCHANT_ID and result.bank_order_id == BANK_ID and result.payment_url == FORM_URL
    assert len(opener.requests) == 1 and reply.closed
    request, timeout = opener.requests[0]
    assert request.full_url == "https://alfa.rbsuat.com/payment/rest/register.do" and request.get_method() == "POST"
    assert timeout == config.timeout_seconds and "credential-must-not-leak" not in request.full_url
    assert request.data is not None
    fields = parse_qs(request.data.decode("utf-8"), strict_parsing=True)
    assert fields["userName"] == ["r-test-api"] and fields["password"] == ["credential-must-not-leak"]
    assert fields["orderNumber"] == [MERCHANT_ID] and fields["amount"] == ["10000"] and fields["currency"] == ["810"]
    assert fields["returnUrl"] == [config.return_url + "?checkout=" + intent.order_ref]
    assert fields["failUrl"] == [config.fail_url + "&checkout=" + intent.order_ref]
    assert fields["expirationDate"] == ["2026-11-20T10:20:00"] and "sessionTimeoutSecs" not in fields
    assert fields["taxSystem"] == ["0"]
    basket = json.loads(fields["orderBundle"][0])
    assert basket["customerDetails"] == {"email": intent.buyer_email}
    positions = basket["cartItems"]["items"]
    assert [(item["positionId"], item["itemCode"], item["itemAmount"], item["itemPrice"]) for item in positions] == [
        ("1", "101", 7_500, 7_500), ("2", "102", 2_500, 2_500),
    ]
    assert all(item["quantity"] == {"value": "1", "measure": "шт"} and "discount" not in item for item in positions)
    assert positions[0]["itemAttributes"] == {"attributes": [
        {"name": "paymentMethod", "value": "4"}, {"name": "paymentObject", "value": "4"},
    ]}
    assert reply.read_sizes == [config.response_limit + 1]


def test_expiry_uses_only_explicit_timezone(config: AlfaConfig, intent: RegistrationIntent):
    opener = BankOpener([response({"orderId": BANK_ID, "formUrl": FORM_URL})])
    AlfaGateway(replace(config, expiration_timezone="Europe/Moscow"), opener=opener).register(intent)
    request = opener.requests[0][0]
    assert request.data is not None
    assert parse_qs(request.data.decode())["expirationDate"] == ["2026-11-20T13:20:00"]


def test_default_registration_gate_blocks_dispatch_but_allows_status(config: AlfaConfig, intent: RegistrationIntent):
    partial = replace(config, registration_enabled=False, receipt=None, expiration_timezone=None)
    opener = BankOpener([response(status_body())])
    gateway = AlfaGateway(partial, opener=opener)
    with pytest.raises(GatewayError) as error:
        gateway.register(intent)
    assert_safe_error(error, "bank_profile_not_ready")
    assert not opener.requests
    assert gateway.status(lookup()).state == GatewayState.paid
    assert len(opener.requests) == 1


@pytest.mark.parametrize("change", [
    {"amount_kopecks": True}, {"amount_kopecks": 10_000.0}, {"currency": "USD"}, {"buyer_email": "x\ny"},
    {"merchant_order_id": "not-an-order"}, {"expires_at": NOW}, {"items": ()},
    {"amount_kopecks": 10**12, "items": (BasketItem("1", "101", "Ticket", 10**12),)},
])
def test_invalid_intent_is_rejected_before_http(config: AlfaConfig, intent: RegistrationIntent, change: dict):
    opener = BankOpener([])
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=opener).register(replace(intent, **change))
    assert_safe_error(error, "bank_invalid_request")
    assert not opener.requests


@pytest.mark.parametrize("change", [
    {"api_base": "http://alfa.rbsuat.com/payment/rest"}, {"api_base": "https://evil.example/payment/rest"},
    {"user_name": "r-demo-operator"}, {"password": "x\ny"}, {"public_origin": "https://event.example:443"},
    {"return_url": "https://evil.example/result"}, {"fail_url": "https://event.example/result#x"},
    {"return_url": "https://event.example/result?checkout="},
    {"payment_origins": ("https://alfa.rbsuat.com/",)}, {"payment_origins": ()},
    {"registration_enabled": 1}, {"currency_code": "978"}, {"timeout_seconds": 0}, {"timeout_seconds": float("inf")},
    {"timeout_seconds": float("nan")}, {"response_limit": True}, {"response_limit": 0}, {"response_limit": 1024**2 + 1},
    {"receipt": None}, {"expiration_timezone": None}, {"expiration_timezone": "No/SuchZone"},
])
def test_bad_config_fails_before_a_gateway_can_be_used(config: AlfaConfig, change: dict):
    with pytest.raises(ValueError) as error:
        replace(config, **change)
    assert "credential-must-not-leak" not in str(error.value)


@pytest.mark.parametrize("changes,detail", [
    ({"errorCode": "private-code"}, "field=errorCode"),
    ({"orderNumber": "private-order"}, "orderNumber_mismatch"),
    ({"currency": 978}, "currency_mismatch expected=810"),
    ({"orderStatus": 4, "paymentAmountInfo": {"paymentState": "REFUNDED", "refundedAmount": 100}}, "field=depositedAmount"),
    ({"orderStatus": 4, "paymentAmountInfo": {"paymentState": "REFUNDED", "refundedAmount": 100, "depositedAmount": 0}}, "refund_exceeds_deposit"),
    ({"orderStatus": 4}, "refund_status_without_amount"),
    ({"orderStatus": 4, "paymentAmountInfo": {
        "paymentState": "REFUNDED", "refundedAmount": 10000, "depositedAmount": 0, "approvedAmount": 9000,
    }}, "refund_approval_mismatch"),
    ({"actionCode": "private-action"}, "invalid_actionCode"),
    ({"chargeback": "private-flag"}, "invalid_chargeback"),
])
def test_status_diagnostics_explain_the_failed_check_without_private_fields(config: AlfaConfig, changes, detail):
    data = status_body(**changes, errorMessage="private-message", cardAuthInfo={"pan": "private-card"})
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")
    diagnostic = error.value.detail
    assert detail in diagnostic and "orderStatus=" in diagnostic and "refundedAmount=" in diagnostic
    assert all(value not in diagnostic for value in ("private-", BANK_ID, MERCHANT_ID, config.password, config.user_name))


@pytest.mark.parametrize("balance,refund,status,state", [
    (0, 10000, 4, "REFUNDED"), (2500, 7500, 4, "REFUNDED"), (7000, 3000, 2, "DEPOSITED"),
])
def test_refund_balance_is_normalized_to_original_capture(config: AlfaConfig, balance, refund, status, state):
    data = status_body(orderStatus=status, paymentAmountInfo={
        "paymentState": state, "approvedAmount": 10000, "depositedAmount": balance, "refundedAmount": refund,
    })
    data.pop("orderId", None)
    observed = AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup())
    assert observed.state == GatewayState.paid
    assert observed.paid_amount_kopecks == 10000 and observed.refunded_amount_kopecks == refund


def test_payment_forms_match_the_api_environment(config: AlfaConfig):
    test_form = "https://uatpayment2way.com"
    live_form = "https://securepayecom.com"
    live_api = "https://payment.alfabank.ru/payment/rest"
    replace(config, payment_origins=(test_form,))
    replace(config, api_base=live_api, payment_origins=(live_form, "https://other.example"))
    with pytest.raises(ValueError, match="ALFA_PAYMENT_ORIGINS"):
        replace(config, payment_origins=(live_form,))
    with pytest.raises(ValueError, match="ALFA_PAYMENT_ORIGINS"):
        replace(config, api_base=live_api, payment_origins=(live_form, test_form))


def test_config_and_gateway_are_immutable_and_fingerprint_tracks_semantics(config: AlfaConfig):
    gateway = AlfaGateway(config, opener=BankOpener([]))
    assert len(gateway.fingerprint) == 64 and not gateway.testing_only
    assert gateway.fingerprint == AlfaGateway(replace(config, password="rotated"), opener=BankOpener([])).fingerprint
    assert gateway.fingerprint == AlfaGateway(replace(config, registration_enabled=False), opener=BankOpener([])).fingerprint
    assert gateway.fingerprint == AlfaGateway(replace(config, timeout_seconds=5, response_limit=128), opener=BankOpener([])).fingerprint
    for change in ({"user_name": "r-other-api"}, {"currency_code": "643"}, {"return_url": "https://event.example/new-result"},
                   {"expiration_timezone": "Europe/Moscow"}, {"receipt": AlfaReceiptProfile(1, 0, 4, 4)}):
        assert gateway.fingerprint != AlfaGateway(replace(config, **change), opener=BankOpener([])).fingerprint
    assert "credential-must-not-leak" not in repr(config) and "r-test-api" not in repr(config)
    assert "credential-must-not-leak" not in repr(gateway)
    with pytest.raises(FrozenInstanceError):
        setattr(gateway, "config", replace(config, registration_enabled=False))


def test_default_transport_verifies_tls_disables_proxy_and_never_follows_redirect(config: AlfaConfig, monkeypatch):
    import integrations.alfa as alfa

    captured = []

    def capture(*handlers):
        captured.extend(handlers)
        return BankOpener([])

    monkeypatch.setattr(alfa, "build_opener", capture)
    AlfaGateway(config)
    proxy = next(handler for handler in captured if isinstance(handler, ProxyHandler))
    https = next(handler for handler in captured if isinstance(handler, HTTPSHandler))
    assert proxy.proxies == {}
    assert https._context.check_hostname is True and https._context.verify_mode == ssl.CERT_REQUIRED
    redirect = next(handler for handler in captured if isinstance(handler, alfa._NoRedirectHandler))
    assert redirect.redirect_request(None, None, 302, "", {}, "https://evil.example") is None


@pytest.mark.parametrize("url", [
    FORM_URL.replace("https:", "http:"), FORM_URL.replace("alfa.rbsuat.com", "alfa.rbsuat.com.evil.example"),
    FORM_URL.replace("https://", "https://user@"), FORM_URL + "#fragment", FORM_URL + f"&mdOrder={BANK_ID}",
    FORM_URL.replace(BANK_ID, "another-order"), FORM_URL.replace("/payment/", "/pay\nment/"),
    FORM_URL.replace("alfa.rbsuat.com", "alfa.rbsuat.com:443"), FORM_URL.replace("mdOrder=", "other="),
    FORM_URL + "&" + "&".join(f"extra{number}=x" for number in range(33)),
])
def test_form_url_requires_exact_origin_and_one_matching_operation(config: AlfaConfig, url: str):
    gateway = AlfaGateway(config, opener=BankOpener([]))
    assert gateway.validate_payment_url(FORM_URL, BANK_ID)
    assert not gateway.validate_payment_url(url, BANK_ID)


@pytest.mark.parametrize("length,accepted", [(2048, True), (2049, False)])
def test_form_url_fits_payment_storage_before_returning_registration(config: AlfaConfig, intent: RegistrationIntent, length: int, accepted: bool):
    prefix = FORM_URL + "&pad="
    url = prefix + "x" * (length - len(prefix))
    gateway = AlfaGateway(config, opener=BankOpener([response({"orderId": BANK_ID, "formUrl": url})]))
    assert gateway.validate_payment_url(url, BANK_ID) is accepted
    if accepted:
        assert gateway.register(intent).payment_url == url
    else:
        with pytest.raises(GatewayError) as error:
            gateway.register(intent)
        assert_safe_error(error, "bank_invalid_response")


@pytest.mark.parametrize("by_merchant", [False, True])
def test_status_uses_order_number_or_order_id_and_own_returned_identity(config: AlfaConfig, by_merchant: bool):
    opener = BankOpener([response(status_body())])
    result = AlfaGateway(config, opener=opener).status(lookup(None if by_merchant else BANK_ID))
    assert result.merchant_order_id == MERCHANT_ID and result.bank_order_id == BANK_ID
    assert (result.amount_kopecks, result.currency, result.paid_amount_kopecks, result.refunded_amount_kopecks) == (10_000, "RUB", 10_000, 0)
    request = opener.requests[0][0]
    assert request.full_url.endswith("/getOrderStatusExtended.do") and request.data is not None
    fields = parse_qs(request.data.decode())
    assert fields["orderNumber" if by_merchant else "orderId"] == [MERCHANT_ID if by_merchant else BANK_ID]
    assert "merchantOrderNumber" not in fields
    assert ("orderId" if by_merchant else "orderNumber") not in fields


def test_documented_numeric_strings_remain_exact_integer_facts(config: AlfaConfig):
    data = status_body(amount="10000", currency=810, orderStatus="2", actionCode="0")
    result = AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup())
    assert result.state == GatewayState.paid and result.amount_kopecks == 10_000


@pytest.mark.parametrize("changes", [
    {"merchant_order_id": "not-an-order"}, {"amount_kopecks": True}, {"currency": "USD"},
    {"bank_order_id": "../../other"}, {"bank_order_id": "a" * 37},
])
def test_invalid_lookup_is_rejected_before_http(config: AlfaConfig, changes: dict):
    opener = BankOpener([])
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=opener).status(replace(lookup(), **changes))
    assert_safe_error(error, "bank_invalid_request")
    assert not opener.requests


@pytest.mark.parametrize("order_status,payment_state,paid,refunded,action,expected", [
    (0, "CREATED", 0, 0, -100, GatewayState.pending), (1, "APPROVED", 0, 0, 0, GatewayState.pending),
    (5, "CREATED", 0, 0, 0, GatewayState.pending), (6, "DECLINED", 0, 0, 200, GatewayState.declined),
    (6, "DECLINED", 0, 0, -2014, GatewayState.declined), (6, "DECLINED", 0, 0, 71015, GatewayState.declined),
    (6, "DECLINED", 0, 0, -2007, GatewayState.closed), (0, "CREATED", 0, 0, -2007, GatewayState.pending),
    (6, "DECLINED", 100, 0, -2007, GatewayState.unknown), (6, "DEPOSITED", 0, 0, -2007, GatewayState.unknown),
    (3, "REVERSED", 0, 0, 0, GatewayState.unknown), (2, "DEPOSITED", 10_000, 0, 0, GatewayState.paid),
    (4, "REFUNDED", 10_000, 10_000, 0, GatewayState.paid), (4, "DEPOSITED", 10_000, 2_500, 0, GatewayState.paid),
    (2, "DEPOSITED", 5_000, 0, 0, GatewayState.unknown), (2, "DEPOSITED", 12_000, 0, 0, GatewayState.unknown),
    (7, "DEPOSITED", 10_000, 0, 0, GatewayState.unknown), (2, "CREATED", 10_000, 0, 0, GatewayState.unknown),
    (2, "DEPOSITED", 10_000, 0, 5, GatewayState.unknown),
])
def test_bank_states_require_consistent_status_and_amounts(
    config: AlfaConfig, order_status: int, payment_state: str, paid: int, refunded: int, action: int, expected: GatewayState,
):
    data = status_body(orderStatus=order_status, actionCode=action, paymentAmountInfo={
        "paymentState": payment_state, "depositedAmount": str(paid), "refundedAmount": str(refunded),
    })
    result = AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup())
    assert result.state == expected
    assert result.paid_amount_kopecks == paid and result.refunded_amount_kopecks == refunded


@pytest.mark.parametrize("chargeback, approved", [(True, 0), (False, 100)])
def test_banked_expiry_with_dispute_or_authorization_is_not_terminal(config: AlfaConfig, chargeback: bool, approved: int):
    data = status_body(orderStatus=6, actionCode="-2007", chargeback=chargeback, paymentAmountInfo={
        "paymentState": "DECLINED", "depositedAmount": 0, "refundedAmount": 0, "approvedAmount": approved,
    })
    result = AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup())
    assert result.state == GatewayState.unknown


def test_chargeback_preserves_money_for_manual_review(config: AlfaConfig):
    result = AlfaGateway(config, opener=BankOpener([response(status_body(chargeback=True))])).status(lookup())
    assert result.state == GatewayState.unknown and result.paid_amount_kopecks == 10_000
    assert result.disputed is True and result.uncertainty_reason.value == "disputed"
    assert (result.provider_order_status, result.provider_action_code, result.provider_payment_state) == (2, 0, "DEPOSITED")


@pytest.mark.parametrize("changes", [
    {"orderNumber": "b" * 32}, {"attributes": []}, {"attributes": None},
    {"attributes": [{"name": "mdOrder", "value": "another-order"}]},
    {"attributes": [{"name": "mdOrder", "value": BANK_ID}, {"name": "mdOrder", "value": BANK_ID}]},
    {"orderId": "another-order"}, {"currency": "643"}, {"currency": "978"}, {"amount": 10_001},
    {"amount": 10_000.0}, {"amount": True}, {"amount": "1e4"}, {"amount": "+10000"},
    {"amount": "١٠٠٠٠"}, {"amount": 2**63}, {"paymentAmountInfo": None},
    {"paymentAmountInfo": {"paymentState": "DEPOSITED", "depositedAmount": 10_000}},
    {"paymentAmountInfo": {"paymentState": "DEPOSITED", "depositedAmount": 100, "refundedAmount": 101}},
    {"paymentAmountInfo": {"paymentState": "DEPOSITED", "depositedAmount": True, "refundedAmount": 0}},
    {"orderStatus": 4}, {"paymentAmountInfo": {"paymentState": "REFUNDED", "depositedAmount": 10_000, "refundedAmount": 0}},
    {"actionCode": True}, {"chargeback": "false"},
])
def test_incomplete_or_mismatched_financial_evidence_is_not_invented(config: AlfaConfig, changes: dict):
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([response(status_body(**changes))])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")


def test_merchant_recovery_requires_returned_bank_id(config: AlfaConfig):
    data = status_body()
    data.pop("attributes")
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([response(data)])).status(lookup(None))
    assert_safe_error(error, "bank_invalid_response")


@pytest.mark.parametrize("operation,error_code,expected", [
    ("register", "1", "bank_unavailable"), ("status", "5", "bank_unavailable"), ("status", "6", "bank_order_not_found"),
])
def test_provider_error_is_only_a_safe_code_not_a_closure(
    config: AlfaConfig, intent: RegistrationIntent, operation: str, error_code: str, expected: str,
):
    opener = BankOpener([response({"errorCode": error_code, "errorMessage": "credential-must-not-leak"})])
    gateway = AlfaGateway(config, opener=opener)
    with pytest.raises(GatewayError) as error:
        gateway.register(intent) if operation == "register" else gateway.status(lookup())
    assert_safe_error(error, expected)
    assert len(opener.requests) == 1


@pytest.mark.parametrize("raw", [
    b"not-json credential-must-not-leak", b"[]", b"null", b"\xff", b'{"errorCode":0,"errorCode":0}',
    b'{"errorCode":NaN}', ("[" * 1200 + "0" + "]" * 1200).encode(),
])
def test_invalid_json_response_is_safe(config: AlfaConfig, raw: bytes):
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([BankResponse(raw)])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")


@pytest.mark.parametrize("headers,status", [
    ({"Content-Type": "text/html"}, 200), ({"Content-Type": "application/json", "Content-Encoding": "gzip"}, 200),
    ({"Content-Type": "application/json", "Content-Length": "10000000"}, 200),
    ({"Content-Type": "application/json", "Content-Length": "invalid"}, 200),
    ({"Content-Type": "application/json"}, 302),
])
def test_invalid_response_metadata_does_not_read_body(config: AlfaConfig, headers: dict[str, str], status: int):
    reply = response(status_body(), headers=headers, status=status)
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([reply])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")
    assert reply.read_sizes == [] and reply.closed


def test_body_cap_applies_even_if_content_length_lies(config: AlfaConfig):
    reply = BankResponse(b"x" * 129, headers={"Content-Type": "application/json", "Content-Length": "1"})
    with pytest.raises(GatewayError) as error:
        AlfaGateway(replace(config, response_limit=128), opener=BankOpener([reply])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")
    assert reply.read_sizes == [129] and reply.closed


@pytest.mark.parametrize("length_delta", [-1, 1])
def test_valid_json_with_inconsistent_content_length_is_not_paid_evidence(config: AlfaConfig, length_delta: int):
    body = json.dumps(status_body()).encode("utf-8")
    reply = BankResponse(body, headers={"Content-Type": "application/json", "Content-Length": str(len(body) + length_delta)})
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([reply])).status(lookup())
    assert_safe_error(error, "bank_invalid_response")
    assert reply.read_sizes == [config.response_limit + 1] and reply.closed


def test_matching_content_length_preserves_complete_deposit_evidence(config: AlfaConfig):
    body = json.dumps(status_body()).encode("utf-8")
    reply = BankResponse(body, headers={"Content-Type": "application/json", "Content-Length": str(len(body))})
    result = AlfaGateway(config, opener=BankOpener([reply])).status(lookup())
    assert result.state == GatewayState.paid and result.paid_amount_kopecks == 10_000
    assert reply.closed


@pytest.mark.parametrize("failure", [
    URLError("credential-must-not-leak"), TimeoutError("credential-must-not-leak"), HTTPException("credential-must-not-leak"),
])
def test_transport_failure_is_not_retried_and_does_not_expose_cause(config: AlfaConfig, intent: RegistrationIntent, failure: Exception):
    opener = BankOpener([failure])
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=opener).register(intent)
    assert_safe_error(error, "bank_unavailable")
    assert len(opener.requests) == 1


def test_http_error_body_is_closed_without_logging_or_retry(config: AlfaConfig, intent: RegistrationIntent):
    body = BytesIO(b"credential-must-not-leak")
    opener = BankOpener([HTTPError(config.api_base, 503, "credential-must-not-leak", Message(), body)])
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=opener).register(intent)
    assert_safe_error(error, "bank_unavailable")
    assert body.closed and len(opener.requests) == 1


@pytest.mark.parametrize("changes", [
    {"orderId": None}, {"formUrl": None}, {"formUrl": FORM_URL.replace("https:", "http:")},
    {"orderNumber": "b" * 32}, {"errorCode": True},
])
def test_registration_requires_its_own_validated_form_and_identity(config: AlfaConfig, intent: RegistrationIntent, changes: dict):
    data = {"orderId": BANK_ID, "formUrl": FORM_URL, **changes}
    with pytest.raises(GatewayError) as error:
        AlfaGateway(config, opener=BankOpener([response(data)])).register(intent)
    assert_safe_error(error, "bank_invalid_response")


@pytest.mark.parametrize("value", [-1, 100, True])
def test_receipt_codes_must_be_explicit_wire_integers(value):
    with pytest.raises(ValueError):
        AlfaReceiptProfile(value, 0, 4, 4)


@pytest.mark.parametrize("status,action,state,expected", [
    (0, 0, "CREATED", True),
    (0, -100, "CREATED", True),
    (0, None, "CREATED", False),
    (0, 0, None, False),
    (1, 0, "CREATED", False),
    (0, 0, "APPROVED", False),
])
def test_resume_requires_an_open_form(config: AlfaConfig, status: int, action: int | None, state: str | None, expected: bool):
    assert AlfaGateway(config, opener=BankOpener([])).can_resume_payment(status, action, state) is expected
