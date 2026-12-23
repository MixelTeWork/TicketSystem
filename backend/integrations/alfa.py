"""Single Alfa r-REST client; merchant qualification and runtime activation are separate."""

from __future__ import annotations

import hashlib
import json
import math
import re
import ssl
from dataclasses import asdict, dataclass, field
from datetime import timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, OpenerDirector, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services.sales.config import is_canonical_https_origin
from services.sales.gateway import (
    PAYMENT_URL_MAX_LENGTH,
    BasketItem,
    GatewayError,
    GatewayState,
    ObservationReason,
    PaymentLookup,
    PaymentObservation,
    Registration,
    RegistrationIntent,
    valid_amount,
    valid_bank_id,
    valid_merchant_id,
    validate_registration_intent,
)
from utils.dates import as_utc_naive

# Reject known environment mix-ups without assuming all merchants share the same form host.
_INCOMPATIBLE_FORM_ORIGINS = {
    "https://alfa.rbsuat.com/payment/rest": {"https://securepayecom.com"},
    "https://payment.alfabank.ru/payment/rest": {"https://alfa.rbsuat.com", "https://uatpayment2way.com"},
}
_EXPIRED_PAYMENT_ACTION = -2007
_MISSING = object()

# Explanations for operators only. Settlement depends on the verified order and monetary facts.
ACTION_DESCRIPTIONS = {
    -2014: "Покупатель открыл форму и не завершил оплату",
    -2013: "Исчерпаны попытки или оплата уже начата в другой вкладке",
    -2009: "Покупатель не вернулся со страницы подтверждения банка",
    _EXPIRED_PAYMENT_ACTION: "Время оплаты истекло",
    -2006: "Не пройдена проверка 3-D Secure",
    -2005: "Не прошла проверка подписи 3-D Secure",
    -100: "Банк ожидает первую попытку оплаты",
    -1: "Процессинг недоступен",
    0: "Запрос обработан без ошибки",
    5: "Банк отклонил карту без уточнения причины",
    121: "Превышен лимит суммы операции по карте",
    910: "Нет связи с банком, выпустившим карту",
    999: "Отказ по результатам проверки на мошенничество",
    1111: "Превышен лимит попыток по карте",
    1115: "Превышен лимит неудачных оплат заказа",
    2007: "Заказ уже оплачен",
    4005: "Заказ отклонён продавцом",
    71015: "Неверно указаны реквизиты карты",
}
_MAX_WIRE_AMOUNT = 999_999_999_999
_MAX_RESPONSE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class AlfaReceiptProfile:
    """Explicit merchant-owned fiscal codes; no tax treatment is inferred by the client."""

    tax_system: int
    tax_type: int
    payment_method: int
    payment_object: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or not 0 <= value <= 99 for value in asdict(self).values()):
            raise ValueError("Alfa fiscal codes must be nonnegative two-digit integers")


@dataclass(frozen=True)
class AlfaConfig:
    api_base: str
    user_name: str = field(repr=False)
    password: str = field(repr=False)
    public_origin: str
    return_url: str
    fail_url: str
    payment_origins: tuple[str, ...]
    expiration_timezone: str | None = None
    receipt: AlfaReceiptProfile | None = None
    registration_enabled: bool = False
    currency_code: str = "810"
    timeout_seconds: float = 10
    response_limit: int = 64 * 1024
    _expiration_zone: ZoneInfo | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.api_base, str) or self.api_base not in _INCOMPATIBLE_FORM_ORIGINS:
            raise ValueError("Alfa API must use a known r-REST endpoint")
        for credential, maximum in ((self.user_name, 100), (self.password, 200)):
            if (
                not isinstance(credential, str)
                or not 1 <= len(credential) <= maximum
                or any(ord(char) < 32 or ord(char) == 127 for char in credential)
            ):
                raise ValueError("Invalid Alfa API credentials")
        if not self.user_name.startswith("r-") or not self.user_name.endswith("-api"):
            raise ValueError("An Alfa r-API account is required")
        if not is_canonical_https_origin(self.public_origin):
            raise ValueError("Alfa return origin must be canonical HTTPS")
        if any(
            _safe_url_origin(value) != self.public_origin or "checkout" in parse_qs(urlsplit(value).query, keep_blank_values=True)
            for value in (self.return_url, self.fail_url)
        ):
            raise ValueError("Alfa return URLs must stay on the approved public origin")
        if (
            not isinstance(self.payment_origins, tuple)
            or not self.payment_origins
            or any(not is_canonical_https_origin(value) for value in self.payment_origins)
            or len(set(self.payment_origins)) != len(self.payment_origins)
        ):
            raise ValueError("Alfa payment origins must be explicit canonical HTTPS origins")
        if not _INCOMPATIBLE_FORM_ORIGINS[self.api_base].isdisjoint(self.payment_origins):
            raise ValueError("TICKETSYSTEM_SALES_ALFA_PAYMENT_ORIGINS and TICKETSYSTEM_SALES_ALFA_API_BASE mix test and production environments")
        if type(self.registration_enabled) is not bool or self.currency_code not in ("810", "643"):
            raise ValueError("Invalid Alfa registration or ruble currency settings")
        if (
            type(self.timeout_seconds) not in (int, float)
            or not math.isfinite(self.timeout_seconds)
            or not 0 < self.timeout_seconds <= 60
            or type(self.response_limit) is not int
            or not 1 <= self.response_limit <= _MAX_RESPONSE_BYTES
        ):
            raise ValueError("Invalid Alfa timeout or response limit")
        if self.receipt is not None and not isinstance(self.receipt, AlfaReceiptProfile):
            raise ValueError("Alfa receipt profile must be explicit")
        if self.expiration_timezone is not None:
            if not isinstance(self.expiration_timezone, str) or not self.expiration_timezone:
                raise ValueError("Invalid Alfa expiration timezone")
            try:
                zone = ZoneInfo(self.expiration_timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("Unknown Alfa expiration timezone") from None
            object.__setattr__(self, "_expiration_zone", zone)
        if self.registration_enabled and (self.receipt is None or self._expiration_zone is None):
            raise ValueError("Enabling Alfa registration requires an explicit fiscal and expiration profile")


@dataclass(frozen=True, init=False)
class AlfaGateway:
    """No automatic registration retry, closure inference, callback trust or raw response logging."""

    config: AlfaConfig = field(repr=False)
    _opener: OpenerDirector = field(repr=False)
    _fingerprint: str = field(repr=False)

    def __init__(self, config: AlfaConfig, *, opener: OpenerDirector | None = None) -> None:
        object.__setattr__(self, "config", config)
        object.__setattr__(
            self,
            "_opener",
            opener
            if opener is not None
            else build_opener(
                ProxyHandler({}),
                HTTPSHandler(context=ssl.create_default_context()),
                _NoRedirectHandler(),
            ),
        )
        profile = {
            "protocol": "alfa-r-rest-v1",
            "api_base": config.api_base,
            "user_name": config.user_name,
            "public_origin": config.public_origin,
            "return_url": config.return_url,
            "fail_url": config.fail_url,
            "payment_origins": sorted(config.payment_origins),
            "currency_code": config.currency_code,
            "expiration_timezone": config.expiration_timezone,
            "receipt": asdict(config.receipt) if config.receipt is not None else None,
        }
        fingerprint = hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        object.__setattr__(self, "_fingerprint", fingerprint)

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    @property
    def testing_only(self) -> bool:
        return False

    def validate_registration(self, intent: RegistrationIntent) -> None:
        if not self.config.registration_enabled or self.config.receipt is None or self.config._expiration_zone is None:
            raise GatewayError("bank_profile_not_ready")
        validate_registration_intent(intent)
        if intent.amount_kopecks > _MAX_WIRE_AMOUNT or any(item.amount_kopecks > _MAX_WIRE_AMOUNT for item in intent.items):
            raise GatewayError("bank_invalid_request")

    def can_resume_payment(self, order_status: int | None, action_code: int | None, payment_state: str | None) -> bool:
        return order_status == 0 and action_code in (0, -100) and payment_state == "CREATED"

    def validate_payment_url(self, url: str, bank_order_id: str) -> bool:
        if (
            not isinstance(url, str)
            or len(url) > PAYMENT_URL_MAX_LENGTH
            or not valid_bank_id(bank_order_id)
            or len(bank_order_id) > 36
            or _safe_url_origin(url) not in self.config.payment_origins
        ):
            return False
        try:
            parameters = parse_qs(urlsplit(url).query, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        except ValueError:
            return False
        return parameters.get("mdOrder") == [bank_order_id]

    def _post(self, method: str, fields: dict[str, str]) -> dict[str, object]:
        body = urlencode({"userName": self.config.user_name, "password": self.config.password, **fields}).encode("utf-8")
        request = Request(
            f"{self.config.api_base}/{method}",
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8", "Accept": "application/json", "Accept-Encoding": "identity"},
        )
        declared_length: int | None = None
        try:
            with self._opener.open(request, timeout=self.config.timeout_seconds) as response:
                if response.getcode() != 200:
                    raise GatewayError("bank_invalid_response", detail=f"http_status={response.getcode()}")
                if response.headers.get_content_type() != "application/json":
                    raise GatewayError("bank_invalid_response", detail="unexpected_content_type")
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise GatewayError("bank_invalid_response", detail="unexpected_content_encoding")
                length = response.headers.get("Content-Length")
                if length is not None:
                    if not length.isascii() or not length.isdecimal() or len(length) > 10:
                        raise GatewayError("bank_invalid_response", detail="invalid_content_length")
                    declared_length = int(length)
                    if declared_length > self.config.response_limit:
                        raise GatewayError("bank_invalid_response", detail=f"content_too_large declared_bytes={declared_length}")
                raw = response.read(self.config.response_limit + 1)
        except HTTPError as error:
            try:
                error.close()
            finally:
                raise GatewayError("bank_unavailable", detail=f"http_status={error.code}") from None
        except (URLError, OSError, HTTPException) as error:
            cause = error.reason if isinstance(error, URLError) else error
            raise GatewayError("bank_unavailable", detail=f"transport={type(cause).__name__} errno={getattr(cause, 'errno', None)}") from None
        if not isinstance(raw, bytes):
            raise GatewayError("bank_invalid_response", detail="expected_bytes")
        if len(raw) > self.config.response_limit or declared_length is not None and len(raw) != declared_length:
            detail = f"length_mismatch bytes={len(raw)} declared={declared_length} limit={self.config.response_limit}"
            raise GatewayError("bank_invalid_response", detail=detail)
        try:
            result = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        except (ValueError, RecursionError) as error:
            reason = type(error).__name__
            if error.args in (("Duplicate JSON key",), ("Non-finite JSON number",)):
                reason = error.args[0]
            position = getattr(error, "pos", getattr(error, "start", None))
            raise GatewayError("bank_invalid_response", detail=f"json={reason} position={position} bytes={len(raw)}") from None
        if not isinstance(result, dict):
            raise GatewayError("bank_invalid_response", detail=f"expected_object type={type(result).__name__}")
        return result

    def _basket(self, intent: RegistrationIntent) -> dict[str, object]:
        receipt = self.config.receipt
        assert receipt is not None  # validate_registration is required before constructing the wire request.

        def position(item: BasketItem) -> dict[str, object]:
            return {
                "positionId": item.position_id,
                "itemCode": item.item_code,
                "name": item.name,
                "quantity": {"value": "1", "measure": "шт"},
                "itemAmount": item.amount_kopecks,
                "itemPrice": item.amount_kopecks,
                "tax": {"taxType": receipt.tax_type},
                "itemAttributes": {
                    "attributes": [
                        {"name": "paymentMethod", "value": str(receipt.payment_method)},
                        {"name": "paymentObject", "value": str(receipt.payment_object)},
                    ]
                },
            }

        return {"customerDetails": {"email": intent.buyer_email}, "cartItems": {"items": [position(item) for item in intent.items]}}

    def register(self, intent: RegistrationIntent) -> Registration:
        self.validate_registration(intent)
        zone = self.config._expiration_zone
        receipt = self.config.receipt
        assert zone is not None and receipt is not None
        expiration = as_utc_naive(intent.expires_at).replace(tzinfo=timezone.utc).astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S")
        result = self._post(
            "register.do",
            {
                "orderNumber": intent.merchant_order_id,
                "amount": str(intent.amount_kopecks),
                "currency": self.config.currency_code,
                "returnUrl": _checkout_url(self.config.return_url, intent.order_ref),
                "failUrl": _checkout_url(self.config.fail_url, intent.order_ref),
                "expirationDate": expiration,
                "taxSystem": str(receipt.tax_system),
                "orderBundle": json.dumps(self._basket(intent), ensure_ascii=False, separators=(",", ":")),
            },
        )
        error = _integer(result.get("errorCode", 0), "errorCode", maximum=999)
        if error:
            raise GatewayError("bank_unavailable", detail=f"errorCode={error}")
        bank_id, payment_url = result.get("orderId"), result.get("formUrl")
        if not valid_bank_id(bank_id) or not isinstance(bank_id, str) or len(bank_id) > 36:
            raise GatewayError("bank_invalid_response", detail="invalid_orderId")
        if not isinstance(payment_url, str) or not self.validate_payment_url(payment_url, bank_id):
            origin = _safe_url_origin(payment_url)
            reason = "unapproved_form_origin" if origin and origin not in self.config.payment_origins else "invalid_formUrl"
            raise GatewayError("bank_invalid_response", detail=reason)
        if "orderNumber" in result and result["orderNumber"] != intent.merchant_order_id:
            raise GatewayError("bank_invalid_response", detail="orderNumber_mismatch")
        return Registration(intent.merchant_order_id, bank_id, payment_url)

    def status(self, lookup: PaymentLookup) -> PaymentObservation:
        if (
            not isinstance(lookup, PaymentLookup)
            or not valid_merchant_id(lookup.merchant_order_id)
            or not valid_amount(lookup.amount_kopecks, minimum=100)
            or lookup.currency != "RUB"
            or lookup.bank_order_id is not None
            and (not valid_bank_id(lookup.bank_order_id) or len(lookup.bank_order_id) > 36)
        ):
            raise GatewayError("bank_invalid_request")
        fields = {"orderId": lookup.bank_order_id} if lookup.bank_order_id is not None else {"orderNumber": lookup.merchant_order_id}
        result = self._post("getOrderStatusExtended.do", fields)
        try:
            return self._parse_status(lookup, result)
        except GatewayError as invalid:
            if invalid.code == "bank_invalid_response":
                invalid.detail += " " + _status_summary(result)
            raise

    def _parse_status(self, lookup: PaymentLookup, result: dict[str, object]) -> PaymentObservation:
        error = _integer(result.get("errorCode", _MISSING), "errorCode", maximum=999)
        if error != 0:
            raise GatewayError("bank_order_not_found" if error == 6 else "bank_unavailable", detail=f"errorCode={error}")
        merchant_id = result.get("orderNumber")
        attributes = result.get("attributes")
        if not isinstance(attributes, list):
            raise GatewayError("bank_invalid_response", detail="invalid_attributes")
        identities = [item.get("value") for item in attributes if isinstance(item, dict) and item.get("name") == "mdOrder"]
        if len(identities) != 1 or not isinstance(identities[0], str):
            raise GatewayError("bank_invalid_response", detail=f"invalid_mdOrder count={len(identities)}")
        bank_id = identities[0]
        if not isinstance(merchant_id, str) or merchant_id != lookup.merchant_order_id:
            raise GatewayError("bank_invalid_response", detail="orderNumber_mismatch")
        if not valid_bank_id(bank_id) or len(bank_id) > 36:
            raise GatewayError("bank_invalid_response", detail="invalid_mdOrder")
        if lookup.bank_order_id is not None and bank_id != lookup.bank_order_id:
            raise GatewayError("bank_invalid_response", detail="mdOrder_mismatch")
        if "orderId" in result and result["orderId"] != bank_id:
            raise GatewayError("bank_invalid_response", detail="orderId_mismatch")
        amount = _integer(result.get("amount", _MISSING), "amount")
        currency = _integer(result.get("currency", _MISSING), "currency", maximum=999)
        if amount != lookup.amount_kopecks:
            raise GatewayError("bank_invalid_response", detail=f"amount_mismatch expected={lookup.amount_kopecks}")
        if currency != int(self.config.currency_code):
            raise GatewayError("bank_invalid_response", detail=f"currency_mismatch expected={self.config.currency_code}")
        payment = result.get("paymentAmountInfo")
        if not isinstance(payment, dict):
            raise GatewayError("bank_invalid_response", detail="invalid_paymentAmountInfo")
        paid = _integer(payment.get("depositedAmount", _MISSING), "depositedAmount")
        refunded = _integer(payment.get("refundedAmount", _MISSING), "refundedAmount")
        order_status = _integer(result.get("orderStatus", _MISSING), "orderStatus", maximum=99)
        action = _action_code(result.get("actionCode"))
        payment_state = payment.get("paymentState")
        if not isinstance(payment_state, str) or not payment_state or len(payment_state) > 32:
            raise GatewayError("bank_invalid_response", detail="invalid_paymentState")
        chargeback = result.get("chargeback", False)
        if type(chargeback) is not bool:
            raise GatewayError("bank_invalid_response", detail="invalid_chargeback")
        # Alfa reduces depositedAmount on refund. The ledger keeps the original
        # capture and cumulative refunds separately. Never add to a gross capture.
        if (
            refunded and paid + refunded == amount and not chargeback and action == 0
            and order_status in (2, 4) and payment_state in ("DEPOSITED", "REFUNDED")
        ):
            if "approvedAmount" in payment and _integer(payment["approvedAmount"], "approvedAmount") != amount:
                raise GatewayError("bank_invalid_response", detail="refund_approval_mismatch")
            paid = amount
        if refunded > paid:
            raise GatewayError("bank_invalid_response", detail="refund_exceeds_deposit")
        if (order_status == 4 or payment_state == "REFUNDED") and refunded == 0:
            raise GatewayError("bank_invalid_response", detail="refund_status_without_amount")
        state = GatewayState.unknown
        if not chargeback and action == 0 and paid == amount and order_status in (2, 4) and payment_state in ("DEPOSITED", "REFUNDED"):
            state = GatewayState.paid
        elif not chargeback and (order_status, payment_state, paid, refunded) == (6, "DECLINED", 0, 0):
            # A rejected attempt can outlive the payment window with its original action code.
            if _integer(payment.get("approvedAmount", 0), "approvedAmount") == 0:
                state = GatewayState.closed if action == _EXPIRED_PAYMENT_ACTION else GatewayState.declined
        elif (
            not chargeback
            and paid == 0
            and refunded == 0
            and order_status in (0, 1, 5, 6)
            and payment_state in ("CREATED", "APPROVED", "DECLINED")
            and ((order_status, payment_state) != (0, "CREATED") or _integer(payment.get("approvedAmount", 0), "approvedAmount") == 0)
        ):
            state = GatewayState.pending
        reason = None
        if state == GatewayState.unknown:
            if chargeback:
                reason = ObservationReason.disputed
            elif order_status == 3 or payment_state == "REVERSED":
                reason = ObservationReason.authorization_reversed
            elif 0 < paid < amount:
                reason = ObservationReason.partial_payment
            elif order_status not in range(7) or payment_state not in ("CREATED", "APPROVED", "DECLINED", "DEPOSITED", "REFUNDED"):
                reason = ObservationReason.unsupported_status
            else:
                reason = ObservationReason.inconsistent_status
        return PaymentObservation(
            merchant_id,
            bank_id,
            amount,
            "RUB",
            paid,
            refunded,
            state,
            uncertainty_reason=reason,
            disputed=chargeback,
            provider_order_status=order_status,
            provider_action_code=action,
            provider_payment_state=payment_state,
        )


def _checkout_url(url: str, order_ref: str) -> str:
    # Public reference only. The bearer token stays in the buyer's browser.
    separator = "&" if urlsplit(url).query else "" if url.endswith("?") else "?"
    return url + separator + urlencode({"checkout": order_ref})


def _safe_url_origin(value: object) -> str | None:
    if not isinstance(value, str) or not value.isascii() or any(ord(char) <= 32 or ord(char) == 127 or char == "\\" for char in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if not is_canonical_https_origin(origin) or "#" in value:
        return None
    return origin


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # HTTPRedirectHandler turns None into HTTPError; the boundary sanitizes it.
        return None


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _status_summary(result: dict[str, object]) -> str:
    """Only protocol fields, never card data, attributes, payer contacts or bank free text."""
    payment = result.get("paymentAmountInfo")
    fields = {key: result.get(key, _MISSING) for key in ("errorCode", "orderStatus", "actionCode", "amount", "currency", "chargeback")}
    if isinstance(payment, dict):
        fields.update({key: payment.get(key, _MISSING) for key in ("paymentState", "approvedAmount", "depositedAmount", "refundedAmount")})

    def describe(key: str, value: object) -> str:
        if value is _MISSING:
            return "missing"
        if value is None:
            return "null"
        if key == "paymentState" and isinstance(value, str) and re.fullmatch(r"[A-Z_]{1,32}", value):
            return value
        if key == "chargeback" and isinstance(value, bool):
            return str(value)
        if type(value) in (str, int) and re.fullmatch(r"-?[0-9]{1,20}", str(value)):
            return str(value)
        return f"invalid({type(value).__name__})"

    return " ".join(f"{key}={describe(key, value)}" for key, value in fields.items())


def _integer(value: object, field_name: str = "number", *, maximum: int = 2**63 - 1) -> int:
    if type(value) is int:
        number = value
    elif isinstance(value, str) and 1 <= len(value) <= 20 and value.isascii() and value.isdecimal():
        number = int(value)
    else:
        raise GatewayError("bank_invalid_response", detail=f"invalid_integer field={field_name}")
    if not 0 <= number <= maximum:
        raise GatewayError("bank_invalid_response", detail=f"out_of_range field={field_name}")
    return number


def _action_code(value: object) -> int:
    if type(value) is int and -99999 <= value <= 99999:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,5}", value):
        return int(value)
    raise GatewayError("bank_invalid_response", detail="invalid_actionCode")
