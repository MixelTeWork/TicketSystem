"""Local Alfa-wire and verified-TLS SMTP peers for the isolated browser E2E network.

Run only on the internal Compose network. The nginx frontend must never publish
the /__control paths. No real card data, bank credentials or SMTP accounts belong
in this service; accepted email addresses deliberately use the .test TLD.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import re
import socket
import ssl
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import StreamRequestHandler, TCPServer, ThreadingMixIn
from typing import Any
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

MAX_MESSAGE_BYTES = 24 * 1024 * 1024
MAX_CAPTURE_BYTES = 128 * 1024 * 1024
MAX_PROXY_RESPONSE_BYTES = 1024 * 1024
STATUS_HOLD_SECONDS = 10
_APP_PREFIX = "/api/public/sales/v1/"
_APP_PROXY_PREFIX = "/__app" + _APP_PREFIX
_HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}
_REGISTRATION_MODES = {"normal", "lost_response", "drop_before", "reject_registration"}
_SMTP_MODES = {"normal", "lost_response", "reject_data", "transient_recipient"}
_PAYMENT_STATES = {"pending", "paid", "declined", "expired", "refunded", "half_refunded", "partial", "disputed"}


class InvalidRequest(ValueError):
    pass


@dataclass
class BankOrder:
    merchant_id: str
    bank_id: str
    amount: int
    currency: str
    return_url: str
    fail_url: str
    expires_at: datetime
    basket: dict[str, Any]
    state: str = "pending"
    callback_enabled: bool = True
    status_calls: int = 0

    def effective_state(self) -> str:
        if self.state == "pending" and datetime.now(timezone.utc) >= self.expires_at:
            return "expired"
        return self.state

    def observation(self) -> dict[str, object]:
        state = self.effective_state()
        paid = self.amount if state in {"paid", "refunded", "half_refunded", "disputed"} else self.amount // 2 if state == "partial" else 0
        refunded = self.amount if state == "refunded" else self.amount // 2 if state == "half_refunded" else 0
        return {
            "errorCode": "0",
            "orderNumber": self.merchant_id,
            "orderId": self.bank_id,
            "orderStatus": 4 if state == "refunded" else 2 if paid else 6 if state in {"declined", "expired"} else 0,
            "actionCode": {"expired": -2007, "declined": -2006}.get(state, 0),
            "amount": self.amount,
            "currency": self.currency,
            "attributes": [{"name": "mdOrder", "value": self.bank_id}],
            "paymentAmountInfo": {
                "paymentState": "REFUNDED" if state == "refunded" else "DEPOSITED" if paid else "DECLINED" if state != "pending" else "CREATED",
                "depositedAmount": paid - refunded,
                **({"approvedAmount": paid} if refunded else {}),
                "refundedAmount": refunded,
            },
            "chargeback": state == "disputed",
        }


@dataclass
class CapturedMessage:
    message_id: int
    sender: str
    recipient: str
    raw: bytes = field(repr=False)
    acknowledged: bool = False

    def metadata(self) -> dict[str, object]:
        message = BytesParser(policy=policy.default).parsebytes(self.raw)
        attachments = [
            {
                "filename": part.get_filename(),
                "contentType": part.get_content_type(),
                "bytes": len(part.get_payload(decode=True) or b""),
                "sha256": hashlib.sha256(part.get_payload(decode=True) or b"").hexdigest(),
            }
            for part in message.iter_attachments()
        ]
        return {
            "id": self.message_id,
            "from": self.sender,
            "to": self.recipient,
            "subject": str(message.get("Subject", "")),
            "messageId": str(message.get("Message-ID", "")),
            "bytes": len(self.raw),
            "acknowledged": self.acknowledged,
            "attachments": attachments,
        }

    def details(self) -> dict[str, object]:
        message = BytesParser(policy=policy.default).parsebytes(self.raw)
        result = self.metadata()
        result["rawBase64"] = base64.b64encode(self.raw).decode("ascii")
        result["attachments"] = [
            {
                "filename": part.get_filename(),
                "contentType": part.get_content_type(),
                "base64": base64.b64encode(part.get_payload(decode=True) or b"").decode("ascii"),
            }
            for part in message.iter_attachments()
        ]
        return result


class ProviderState:
    def __init__(self, *, public_origin: str = "https://shop.test", payment_origin: str = "https://bank.test") -> None:
        for origin in (public_origin, payment_origin):
            parsed = urlsplit(origin)
            if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".test") or origin != f"https://{parsed.netloc}":
                raise ValueError("E2E provider origins must be explicit HTTPS .test origins")
        self.public_origin = public_origin
        self.payment_origin = payment_origin
        self.lock = threading.RLock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            for event in getattr(self, "held_status_events", set()):
                event.set()
            self.held_status_events: set[threading.Event] = set()
            self.hold_next_status = False
            self.blocked_status_requests = 0
            self.active_held_status = 0
            self.orders: dict[str, BankOrder] = {}
            self.messages: list[CapturedMessage] = []
            self.registration_modes: list[str] = []
            self.smtp_modes: list[str] = []
            self.reserve_response_modes: list[str] = []
            self.status_response_modes: list[str] = []
            self.registration_calls = 0
            self.status_requests = 0
            self.app_proxy_requests = 0
            self.app_reserve_posts = 0
            self.app_status_gets = 0
            self.app_status_responses_dropped = 0
            self.app_responses_dropped = 0
            self.smtp_attempts = 0
            self.status_failures = 0
            self.callback_enabled = True
            self.callback_attempts = 0
            self.callback_accepted = 0

    def configure(self, data: dict[str, Any]) -> None:
        if set(data) - {
            "action", "registration", "smtp", "statusFailures", "callbackEnabled", "reserveResponses", "holdNextStatus", "statusResponses",
        }:
            raise InvalidRequest("Unknown provider setting")
        registration = data.get("registration", [])
        smtp = data.get("smtp", [])
        reserve = data.get("reserveResponses", [])
        status = data.get("statusResponses", [])
        failures = data.get("statusFailures", 0)
        callback = data.get("callbackEnabled", True)
        hold = data.get("holdNextStatus", False)
        if (
            not isinstance(registration, list)
            or len(registration) > 100
            or any(not isinstance(mode, str) or mode not in _REGISTRATION_MODES for mode in registration)
            or not isinstance(smtp, list)
            or len(smtp) > 100
            or any(not isinstance(mode, str) or mode not in _SMTP_MODES for mode in smtp)
            or not isinstance(reserve, list)
            or len(reserve) > 100
            or any(not isinstance(mode, str) or mode not in {"normal", "lost_response"} for mode in reserve)
            or not isinstance(status, list)
            or len(status) > 100
            or any(not isinstance(mode, str) or mode not in {"normal", "lost_response"} for mode in status)
            or type(failures) is not int
            or not 0 <= failures <= 100
            or type(callback) is not bool
            or type(hold) is not bool
        ):
            raise InvalidRequest("Invalid provider settings")
        with self.lock:
            self.release_status()
            self.hold_next_status = hold
            self.registration_modes = registration.copy()
            self.smtp_modes = smtp.copy()
            self.reserve_response_modes = reserve.copy()
            self.status_response_modes = status.copy()
            self.status_failures = failures
            self.callback_enabled = callback

    def release_status(self) -> None:
        with self.lock:
            self.hold_next_status = False
            for event in self.held_status_events:
                event.set()

    def before_status_response(self) -> None:
        """Hold one actual network request after worker claim, without retaining the state lock."""
        with self.lock:
            self.status_requests += 1
            if not self.hold_next_status:
                return
            self.hold_next_status = False
            event = threading.Event()
            self.held_status_events.add(event)
            self.blocked_status_requests += 1
            self.active_held_status += 1
        try:
            event.wait(STATUS_HOLD_SECONDS)
        finally:
            with self.lock:
                # Reset releases old waiters and starts new counters. An old request
                # must not decrement a new generation's active count afterwards.
                if event in self.held_status_events:
                    self.held_status_events.remove(event)
                    self.active_held_status -= 1

    def register(self, fields: dict[str, str]) -> tuple[BankOrder | None, str]:
        required = {"orderNumber", "amount", "currency", "returnUrl", "failUrl", "expirationDate", "taxSystem", "orderBundle"}
        if not required <= fields.keys() or re.fullmatch(r"[0-9a-f]{32}", fields["orderNumber"]) is None:
            raise InvalidRequest("Invalid merchant intent")
        if not fields["amount"].isdigit() or not 100 <= int(fields["amount"]) <= 999_999_999_999 or fields["currency"] not in {"810", "643"}:
            raise InvalidRequest("Invalid amount or currency")
        for key in ("returnUrl", "failUrl"):
            parsed = urlsplit(fields[key])
            if parsed.username or parsed.password or f"{parsed.scheme}://{parsed.netloc}" != self.public_origin:
                raise InvalidRequest("Return URL is outside the E2E shop")
        try:
            expires = datetime.strptime(fields["expirationDate"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            basket = json.loads(fields["orderBundle"])
            items = basket["cartItems"]["items"]
            if (
                not isinstance(items, list)
                or not items
                or any(type(item["itemAmount"]) is not int or item["itemAmount"] < 100 or item["quantity"]["value"] != "1" for item in items)
                or sum(item["itemAmount"] for item in items) != int(fields["amount"])
            ):
                raise ValueError("Invalid basket")
        except (ValueError, TypeError, KeyError):
            raise InvalidRequest("Invalid fiscal basket or expiry") from None
        with self.lock:
            self.registration_calls += 1
            mode = self.registration_modes.pop(0) if self.registration_modes else "normal"
            if mode in {"drop_before", "reject_registration"}:
                return None, mode
            if len(self.orders) >= 2000:
                raise InvalidRequest("E2E bank capacity exceeded")
            if any(order.merchant_id == fields["orderNumber"] for order in self.orders.values()):
                raise InvalidRequest("Duplicate merchant intent")
            order = BankOrder(
                fields["orderNumber"], str(uuid.uuid4()), int(fields["amount"]), fields["currency"],
                fields["returnUrl"], fields["failUrl"], expires, basket, callback_enabled=self.callback_enabled,
            )
            self.orders[order.bank_id] = order
            return order, mode

    def find_order(self, *, bank_id: str | None = None, merchant_id: str | None = None) -> BankOrder | None:
        with self.lock:
            if bank_id is not None:
                return self.orders.get(bank_id)
            return next((order for order in self.orders.values() if order.merchant_id == merchant_id), None)

    def set_order_state(self, bank_id: str, state: str) -> BankOrder:
        if state not in _PAYMENT_STATES:
            raise InvalidRequest("Invalid payment state")
        with self.lock:
            order = self.orders.get(bank_id)
            if order is None:
                raise InvalidRequest("Unknown bank order")
            order.state = state
            return order

    def snapshot(self) -> dict[str, object]:
        with self.lock:
            return {
                "registrationCalls": self.registration_calls,
                "statusRequests": self.status_requests,
                "holdNextStatus": self.hold_next_status,
                "blockedStatusRequests": self.blocked_status_requests,
                "activeHeldStatus": self.active_held_status,
                "statusCalls": sum(order.status_calls for order in self.orders.values()),
                "appProxyRequests": self.app_proxy_requests,
                "appReservePosts": self.app_reserve_posts,
                "appStatusGets": self.app_status_gets,
                "appStatusResponsesDropped": self.app_status_responses_dropped,
                "appResponsesDropped": self.app_responses_dropped,
                "smtpAttempts": self.smtp_attempts,
                "callbackAttempts": self.callback_attempts,
                "callbackAccepted": self.callback_accepted,
                "orders": [
                    {"bankOrderId": order.bank_id, "merchantOrderId": order.merchant_id, "amount": order.amount,
                     "state": order.effective_state(), "statusCalls": order.status_calls}
                    for order in self.orders.values()
                ],
                "messages": [message.metadata() for message in self.messages],
            }


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def notify(state: ProviderState, order: BankOrder, callback_url: str | None) -> None:
    """Send the reconciliation hint using Alfa's GET callback format."""
    if not order.callback_enabled or callback_url is None:
        return
    parsed = urlsplit(callback_url)
    if f"{parsed.scheme}://{parsed.netloc}" != state.public_origin:
        raise ValueError("Callback must stay on the E2E shop origin")
    query = urlencode({
        "mdOrder": order.bank_id,
        "orderNumber": order.merchant_id,
        "operation": "refunded" if order.state in {"refunded", "half_refunded"} else "deposited",
        "status": int(order.state in {"paid", "refunded", "half_refunded"}),
    })
    request = Request(f"{callback_url}?{query}")
    with state.lock:
        state.callback_attempts += 1
    try:
        opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context()), _NoRedirect())
        with opener.open(request, timeout=3) as response:
            accepted = response.status == 200
    except (OSError, URLError):
        accepted = False
    with state.lock:
        state.callback_accepted += int(accepted)


class ProviderHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], state: ProviderState, *, control_token: str, callback_url: str | None,
        app_address: tuple[str, int] = ("app", 8000),
    ) -> None:
        self.state = state
        self.control_token = control_token
        self.callback_url = callback_url
        # Fixed by the CLI; loopback socket tests inject only their ephemeral upstream port.
        self.app_address = app_address
        super().__init__(address, ProviderHandler)


class ProviderHandler(BaseHTTPRequestHandler):
    server: ProviderHTTPServer

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format: str, *args: object) -> None:
        # Synthetic MIME still contains addresses and ticket codes; logs need no bodies or URLs.
        pass

    def _reply(self, status: int, body: bytes, content_type: str, *, location: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if location is not None:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: object) -> None:
        self._reply(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> bytes:
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not length.isascii() or not length.isdecimal() or not 0 <= int(length) <= 65536:
            raise InvalidRequest("Invalid body size")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise InvalidRequest("Incomplete body")
        return body

    def _form(self, body: bytes) -> dict[str, str]:
        try:
            parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=64)
        except (ValueError, UnicodeError):
            raise InvalidRequest("Invalid form") from None
        if any(len(values) != 1 for values in parsed.values()):
            raise InvalidRequest("Repeated form field")
        return {key: values[0] for key, values in parsed.items()}

    def _authorized_control(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-E2E-Control", "").encode("utf-8"), self.server.control_token.encode("utf-8"))

    def _drop(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _bank_id(self) -> str:
        values = parse_qs(urlsplit(self.path).query, strict_parsing=True, max_num_fields=4)
        if values.keys() != {"mdOrder"} or len(values["mdOrder"]) != 1:
            raise InvalidRequest("A single bank order ID is required")
        return values["mdOrder"][0]

    def _proxy_app(self) -> None:
        """Relay actual public API IO, optionally losing one reserve or readonly status ACK."""
        parsed = urlsplit(self.path)
        relative = parsed.path.removeprefix(_APP_PROXY_PREFIX)
        route = re.fullmatch(
            r"(?:[A-Za-z0-9_-]{1,128}/(?:quotes|orders)|orders/[A-Za-z0-9_-]{1,128}(?:/payment(?:-check)?)?|payment-notifications)",
            relative,
        )
        incoming_headers = list(self.headers.items())
        if (
            not self.path.startswith(_APP_PROXY_PREFIX)
            or parsed.scheme or parsed.netloc or parsed.fragment or route is None
            or len(self.path) > 8192 or len(incoming_headers) > 64
            or sum(len(key) + len(value) for key, value in incoming_headers) > 32768
            or any(len(value) > 8192 or "\r" in value or "\n" in value for _, value in incoming_headers)
            or self.headers.get("Transfer-Encoding") is not None
            or len(self.headers.get_all("Content-Length", [])) > 1
        ):
            raise InvalidRequest("Invalid test proxy request")
        length = self.headers.get("Content-Length", "0")
        if not length.isascii() or not length.isdecimal() or len(length) > 8 or not 0 <= int(length) <= 65536:
            raise InvalidRequest("Invalid test proxy body size")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise InvalidRequest("Incomplete test proxy body")
        connection_headers = {value.strip().lower() for value in self.headers.get("Connection", "").split(",")}
        excluded = _HOP_HEADERS | connection_headers | {"host", "content-length", "x-e2e-control"}
        headers = {key: value for key, value in incoming_headers if key.lower() not in excluded}
        headers["Host"] = urlsplit(self.server.state.public_origin).netloc
        if self.headers.get("Content-Length") is not None:
            headers["Content-Length"] = str(len(body))
        upstream_path = _APP_PREFIX + relative + ("?" + parsed.query if parsed.query else "")
        reserve = self.command == "POST" and re.fullmatch(r"[A-Za-z0-9_-]{1,128}/orders", relative) is not None
        status_get = self.command == "GET" and re.fullmatch(r"orders/[A-Za-z0-9_-]{1,128}", relative) is not None
        with self.server.state.lock:
            self.server.state.app_proxy_requests += 1
            self.server.state.app_reserve_posts += int(reserve)
            self.server.state.app_status_gets += int(status_get)
        connection = HTTPConnection(*self.server.app_address, timeout=15)
        try:
            connection.request(self.command, upstream_path, body=body if body or self.command == "POST" else None, headers=headers)
            response = connection.getresponse()
            response_headers = response.getheaders()
            declared = response.getheader("Content-Length")
            if (
                len(response_headers) > 64
                or sum(len(key) + len(value) for key, value in response_headers) > 32768
                or any(len(value) > 8192 or "\r" in value or "\n" in value for _, value in response_headers)
                or declared is not None and (
                    not declared.isascii() or not declared.isdecimal() or len(declared) > 10 or int(declared) > MAX_PROXY_RESPONSE_BYTES
                )
            ):
                raise InvalidRequest("Invalid test proxy response headers")
            raw = response.read(MAX_PROXY_RESPONSE_BYTES + 1)
            if len(raw) > MAX_PROXY_RESPONSE_BYTES or declared is not None and len(raw) != int(declared):
                raise InvalidRequest("Invalid test proxy response body")
        except (OSError, HTTPException, InvalidRequest):
            self._json(502, {"error": "e2e_app_upstream_unavailable"})
            return
        finally:
            connection.close()
        # App has completed the response (and any reserve COMMIT) before these
        # queues are touched. No write or successful response is manufactured here.
        with self.server.state.lock:
            mode = "normal"
            if reserve and 200 <= response.status < 300 and self.server.state.reserve_response_modes:
                mode = self.server.state.reserve_response_modes.pop(0)
            elif status_get and 200 <= response.status < 300 and self.server.state.status_response_modes:
                mode = self.server.state.status_response_modes.pop(0)
            if mode == "lost_response":
                self.server.state.app_responses_dropped += 1
                self.server.state.app_status_responses_dropped += int(status_get)
        if mode == "lost_response":
            self._drop()
            return
        response_connection = {value.strip().lower() for value in (response.getheader("Connection") or "").split(",")}
        self.send_response_only(response.status, response.reason)
        for key, value in response_headers:
            if key.lower() not in _HOP_HEADERS | response_connection | {"content-length"}:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        try:
            if self.path.startswith("/__app/"):
                self._proxy_app()
            else:
                self._json(404, {"error": "not_found"})
        except (InvalidRequest, ValueError, UnicodeError):
            self._json(400, {"error": "invalid_request"})

    def do_GET(self) -> None:
        try:
            if self.path.startswith("/__app/"):
                self._proxy_app()
                return
            path = urlsplit(self.path).path
            if path == "/health":
                self._json(200, {"status": "ok", "testingOnly": True})
            elif path.startswith("/__control"):
                if not self._authorized_control():
                    self._json(403, {"error": "control_denied"})
                elif path == "/__control":
                    self._json(200, self.server.state.snapshot())
                elif re.fullmatch(r"/__control/orders/[A-Za-z0-9_-]{1,36}", path):
                    with self.server.state.lock:
                        order = self.server.state.find_order(bank_id=path.rsplit("/", 1)[1])
                        if order is None:
                            self._json(404, {"error": "not_found"})
                        else:
                            self._json(200, {
                                "bankOrderId": order.bank_id, "merchantOrderId": order.merchant_id,
                                "amount": order.amount, "currency": order.currency, "basket": order.basket,
                                "expiresAt": order.expires_at.isoformat(), "state": order.effective_state(),
                            })
                elif re.fullmatch(r"/__control/messages/[1-9][0-9]*", path):
                    message_id = int(path.rsplit("/", 1)[1])
                    with self.server.state.lock:
                        message = next((message for message in self.server.state.messages if message.message_id == message_id), None)
                        self._json(404 if message is None else 200, {"error": "not_found"} if message is None else message.details())
                else:
                    self._json(404, {"error": "not_found"})
            elif path == "/payment":
                order = self.server.state.find_order(bank_id=self._bank_id())
                if order is None:
                    self._json(404, {"error": "unknown_bank_order"})
                    return
                state = order.effective_state()
                buttons = "" if state != "pending" else (
                    '<button name="action" value="pay">Оплатить тестовый заказ</button>'
                    '<button name="action" value="decline">Отклонить платёж</button>'
                    '<button name="action" value="cancel">Вернуться без оплаты</button>'
                )
                document = (
                    '<!doctype html><html lang="ru"><meta charset="utf-8"><link rel="icon" href="data:,"><title>Тестовый банк</title>'
                    '<h1>Локальная тестовая оплата</h1><p>Настоящие деньги и данные карты не используются.</p>'
                    f'<p data-testid="bank-amount">Сумма: {order.amount / 100:.2f} ₽</p><p>Статус: {html.escape(state)}</p>'
                    f'<form method="post" action="/pay?{urlencode({"mdOrder": order.bank_id})}">{buttons}</form>'
                    f'<a href="{html.escape(order.return_url, quote=True)}">Вернуться к заказу</a></html>'
                )
                self._reply(200, document.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._json(404, {"error": "not_found"})
        except (InvalidRequest, ValueError, UnicodeError):
            self._json(400, {"error": "invalid_request"})

    def do_POST(self) -> None:
        try:
            if self.path.startswith("/__app/"):
                self._proxy_app()
                return
            path = urlsplit(self.path).path
            if path == "/__control":
                if not self._authorized_control():
                    self._json(403, {"error": "control_denied"})
                    return
                data = json.loads(self._body())
                if not isinstance(data, dict):
                    raise InvalidRequest("Expected a control object")
                action = data.get("action", "configure")
                if action == "reset":
                    self.server.state.reset()
                elif action == "release-status":
                    self.server.state.release_status()
                elif action == "configure":
                    self.server.state.configure(data)
                elif action == "order":
                    order = self.server.state.set_order_state(data.get("bankOrderId", ""), data.get("state", ""))
                    notify(self.server.state, order, self.server.callback_url)
                else:
                    raise InvalidRequest("Invalid control action")
                self._json(200, self.server.state.snapshot())
                return
            fields = self._form(self._body())
            if path.startswith("/payment/rest/"):
                if fields.get("userName") != "r-e2e-api" or fields.get("password") != "e2e-bank-password":
                    self._json(200, {"errorCode": "5"})
                elif path == "/payment/rest/register.do":
                    order, mode = self.server.state.register(fields)
                    if mode in {"lost_response", "drop_before"}:
                        self._drop()
                    elif mode == "reject_registration":
                        self._json(503, {"error": "synthetic_failure"})
                    else:
                        assert order is not None
                        self._json(200, {"orderId": order.bank_id, "formUrl": self.server.state.payment_origin + "/payment?" +
                                         urlencode({"mdOrder": order.bank_id}), "orderNumber": order.merchant_id})
                elif path == "/payment/rest/getOrderStatusExtended.do":
                    if set(fields) not in ({"userName", "password", "orderId"}, {"userName", "password", "orderNumber"}):
                        raise InvalidRequest("Invalid status identity")
                    self.server.state.before_status_response()
                    with self.server.state.lock:
                        if self.server.state.status_failures:
                            self.server.state.status_failures -= 1
                            self._json(503, {"error": "synthetic_failure"})
                            return
                        order = self.server.state.find_order(bank_id=fields.get("orderId"), merchant_id=fields.get("orderNumber"))
                        if order is None:
                            self._json(200, {"errorCode": "6"})
                        else:
                            order.status_calls += 1
                            self._json(200, order.observation())
                else:
                    self._json(404, {"error": "not_found"})
            elif path == "/pay":
                action = fields.get("action")
                with self.server.state.lock:
                    order = self.server.state.find_order(bank_id=self._bank_id())
                    if order is None or action not in {"pay", "decline", "cancel"}:
                        raise InvalidRequest("Invalid payment")
                    if order.effective_state() != "pending":
                        self._json(409, {"error": "payment_unavailable"})
                        return
                    if action != "cancel":
                        order.state = "paid" if action == "pay" else "declined"
                if action != "cancel":
                    notify(self.server.state, order, self.server.callback_url)
                location = order.return_url if action == "pay" else order.fail_url
                self._reply(303, b"", "text/plain", location=location)
            else:
                self._json(404, {"error": "not_found"})
        except (BrokenPipeError, ConnectionResetError):
            # An intentionally killed worker can disappear while this peer holds
            # its status response; that expected disconnect needs no server traceback.
            return
        except (InvalidRequest, ValueError, TypeError, KeyError, UnicodeError):
            self._json(400, {"error": "invalid_request"})


class SMTPServer(ThreadingMixIn, TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], state: ProviderState, context: ssl.SSLContext, *, username: str, password: str) -> None:
        self.state = state
        self.context = context
        self.username = username
        self.password = password
        super().__init__(address, SMTPHandler)

    def get_request(self) -> tuple[ssl.SSLSocket, Any]:
        connection, address = super().get_request()
        connection.settimeout(10)
        try:
            return self.context.wrap_socket(connection, server_side=True), address
        except OSError:
            connection.close()
            raise


class SMTPHandler(StreamRequestHandler):
    server: SMTPServer

    def _reply(self, value: str) -> None:
        self.wfile.write(value.encode("ascii") + b"\r\n")
        self.wfile.flush()

    def _line(self) -> bytes:
        value = self.rfile.readline(65538)
        if len(value) > 65536 or not value.endswith(b"\r\n"):
            raise InvalidRequest("Invalid SMTP line")
        return value[:-2]

    def _credentials(self, value: str) -> tuple[str, str]:
        mechanism, _, initial = value.partition(" ")
        try:
            if mechanism.upper() == "PLAIN":
                if not initial:
                    self._reply("334 ")
                    initial = self._line().decode("ascii")
                parts = base64.b64decode(initial, validate=True).split(b"\0")
                if len(parts) != 3:
                    raise ValueError("Invalid PLAIN auth")
                return parts[1].decode("utf-8"), parts[2].decode("utf-8")
            if mechanism.upper() == "LOGIN":
                if not initial:
                    self._reply("334 VXNlcm5hbWU6")
                    initial = self._line().decode("ascii")
                username = base64.b64decode(initial, validate=True).decode("utf-8")
                self._reply("334 UGFzc3dvcmQ6")
                return username, base64.b64decode(self._line(), validate=True).decode("utf-8")
        except (ValueError, UnicodeError):
            raise InvalidRequest("Invalid SMTP auth") from None
        raise InvalidRequest("Unsupported SMTP auth")

    def _address(self, value: str, prefix: str) -> str:
        # No external relay even if the isolated fixture is accidentally given a real address.
        match = re.fullmatch(re.escape(prefix) + r"<([^<>\s]+@[^<>\s]+\.test)>(?: SIZE=[0-9]+)?", value, flags=re.IGNORECASE)
        if match is None:
            raise InvalidRequest("Only synthetic .test addresses are accepted")
        return match[1]

    def handle(self) -> None:
        try:
            self._conversation()
        except (OSError, InvalidRequest, UnicodeError):
            return

    def _conversation(self) -> None:
        self._reply("220 mail.test E2E SMTP")
        authenticated = False
        sender: str | None = None
        recipient: str | None = None
        mode = "normal"
        for _ in range(500):
            line = self._line().decode("ascii")
            command, _, value = line.partition(" ")
            command = command.upper()
            if command in {"EHLO", "HELO"}:
                self._reply("250-mail.test")
                self._reply("250-AUTH PLAIN LOGIN")
                self._reply(f"250 SIZE {MAX_MESSAGE_BYTES}")
            elif command == "AUTH":
                username, password = self._credentials(value)
                authenticated = (
                    hmac.compare_digest(username.encode("utf-8"), self.server.username.encode("utf-8"))
                    and hmac.compare_digest(password.encode("utf-8"), self.server.password.encode("utf-8"))
                )
                self._reply("235 2.7.0 Authenticated" if authenticated else "535 5.7.8 Invalid credentials")
            elif command == "QUIT":
                self._reply("221 Bye")
                return
            elif command == "NOOP":
                self._reply("250 OK")
            elif command == "RSET":
                sender = recipient = None
                self._reply("250 OK")
            elif command in {"MAIL", "RCPT", "DATA"} and not authenticated:
                self._reply("530 Authentication required")
            elif command == "MAIL":
                sender = self._address(value, "FROM:")
                recipient = None
                with self.server.state.lock:
                    mode = self.server.state.smtp_modes.pop(0) if self.server.state.smtp_modes else "normal"
                self._reply("250 OK")
            elif command == "RCPT":
                if sender is None:
                    self._reply("503 MAIL required")
                elif mode == "transient_recipient":
                    self._reply("451 4.2.0 Synthetic temporary rejection")
                elif recipient is not None:
                    self._reply("452 One recipient per E2E message")
                else:
                    recipient = self._address(value, "TO:")
                    self._reply("250 OK")
            elif command == "DATA":
                if sender is None or recipient is None:
                    self._reply("503 MAIL and RCPT required")
                    continue
                self._reply("354 End with <CRLF>.<CRLF>")
                raw = bytearray()
                while True:
                    message_line = self._line()
                    if message_line == b".":
                        break
                    raw.extend((message_line[1:] if message_line.startswith(b"..") else message_line) + b"\r\n")
                    if len(raw) > MAX_MESSAGE_BYTES:
                        self._reply("552 Message too large")
                        return
                with self.server.state.lock:
                    self.server.state.smtp_attempts += 1
                    if mode == "reject_data":
                        self._reply("554 5.3.0 Synthetic rejection")
                    elif (
                        len(self.server.state.messages) >= 1000
                        or sum(len(message.raw) for message in self.server.state.messages) + len(raw) > MAX_CAPTURE_BYTES
                    ):
                        self._reply("452 Capture storage full")
                    else:
                        message = CapturedMessage(len(self.server.state.messages) + 1, sender, recipient, bytes(raw))
                        self.server.state.messages.append(message)
                        if mode == "lost_response":
                            return
                        self._reply("250 2.0.0 Accepted")
                        message.acknowledged = True
                sender = recipient = None
            else:
                self._reply("502 Command not implemented")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=int, default=8081)
    parser.add_argument("--smtp-port", type=int, default=2465)
    args = parser.parse_args()
    state = ProviderState(
        public_origin=os.environ.get("E2E_PUBLIC_ORIGIN", "https://shop.test"),
        payment_origin=os.environ.get("E2E_PAYMENT_ORIGIN", "https://bank.test"),
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(os.environ.get("E2E_TLS_CERT", "/certs/server.pem"), os.environ.get("E2E_TLS_KEY", "/certs/server.key"))
    smtp = SMTPServer(
        ("0.0.0.0", args.smtp_port), state, context,
        username=os.environ.get("E2E_SMTP_USERNAME", "e2e-smtp"), password=os.environ.get("E2E_SMTP_PASSWORD", "e2e-password"),
    )
    callback = os.environ.get("E2E_CALLBACK_URL", state.public_origin + "/api/public/sales/v1/payment-notifications")
    if os.environ.get("E2E_CALLBACK_ENABLED", "1") == "0":
        callback = None
    http = ProviderHTTPServer(
        ("0.0.0.0", args.http_port), state,
        control_token=os.environ.get("E2E_CONTROL_TOKEN", "e2e-control-only"), callback_url=callback,
    )
    thread = threading.Thread(target=smtp.serve_forever, name="e2e-smtp", daemon=True)
    thread.start()
    try:
        http.serve_forever()
    finally:
        http.server_close()
        smtp.shutdown()
        smtp.server_close()


if __name__ == "__main__":
    main()
