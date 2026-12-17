"""Network checks for the local peers; all sockets stay on loopback."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import smtplib
import socket
import ssl
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from unittest.mock import patch


def _load_providers():
    spec = importlib.util.spec_from_file_location("e2e_providers", Path(__file__).resolve().parents[1] / "providers.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


providers = _load_providers()
MERCHANT_ID = "a" * 32
CONTROL_TOKEN = "control-test-only"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def registration_fields() -> dict[str, str]:
    return {
        "userName": "r-e2e-api",
        "password": "e2e-bank-password",
        "orderNumber": MERCHANT_ID,
        "amount": "15000",
        "currency": "810",
        "returnUrl": "https://shop.test/tickets/result",
        "failUrl": "https://shop.test/tickets/result?failed=1",
        "expirationDate": (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%S"),
        "taxSystem": "0",
        "orderBundle": json.dumps({
            "customerDetails": {"email": "buyer@example.test"},
            "cartItems": {"items": [
                {"positionId": "1", "itemCode": "101", "itemAmount": 10000, "quantity": {"value": "1"}},
                {"positionId": "2", "itemCode": "102", "itemAmount": 5000, "quantity": {"value": "1"}},
            ]},
        }),
    }


class BankNetworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = providers.ProviderState()
        self.server = providers.ProviderHTTPServer(("127.0.0.1", 0), self.state, control_token=CONTROL_TOKEN, callback_url=None)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def post_form(self, path: str, fields: dict[str, str]) -> dict[str, object]:
        request = Request(self.origin + path, data=urlencode(fields).encode("utf-8"), method="POST")
        with self.opener.open(request, timeout=2) as response:
            return json.load(response)

    def control(self, data: object) -> dict[str, object]:
        request = Request(
            self.origin + "/__control", data=json.dumps(data).encode("utf-8"), method="POST",
            headers={"X-E2E-Control": CONTROL_TOKEN, "Content-Type": "application/json"},
        )
        with self.opener.open(request, timeout=2) as response:
            return json.load(response)

    def status(self, bank_id: str | None = None) -> dict[str, object]:
        identity = {"orderId": bank_id} if bank_id is not None else {"orderNumber": MERCHANT_ID}
        return self.post_form("/payment/rest/getOrderStatusExtended.do", {
            "userName": "r-e2e-api", "password": "e2e-bank-password", **identity,
        })

    def test_registration_status_payment_and_redirect_keep_original_amount(self) -> None:
        registration = self.post_form("/payment/rest/register.do", registration_fields())
        bank_id = registration["orderId"]
        self.assertIn("mdOrder=" + bank_id, registration["formUrl"])
        self.assertEqual(self.status()["paymentAmountInfo"]["depositedAmount"], 0)
        request = Request(self.origin + "/pay?" + urlencode({"mdOrder": bank_id}), data=b"action=pay", method="POST")
        with self.assertRaises(HTTPError) as redirect:
            self.opener.open(request, timeout=2)
        self.assertEqual(redirect.exception.code, 303)
        self.assertEqual(redirect.exception.headers["Location"], "https://shop.test/tickets/result")
        paid = self.status(bank_id)
        self.assertEqual(paid["orderNumber"], MERCHANT_ID)
        self.assertEqual(paid["amount"], 15000)
        self.assertEqual(paid["paymentAmountInfo"], {"paymentState": "DEPOSITED", "depositedAmount": 15000, "refundedAmount": 0})
        self.assertEqual(self.state.registration_calls, 1)

    def test_lost_registration_response_leaves_one_recoverable_bank_order(self) -> None:
        self.control({"registration": ["lost_response"]})
        with self.assertRaises((URLError, OSError)):
            self.post_form("/payment/rest/register.do", registration_fields())
        restored = self.status()
        self.assertEqual(restored["errorCode"], "0")
        self.assertEqual(restored["orderNumber"], MERCHANT_ID)
        self.assertEqual(len(self.state.orders), 1)
        self.assertEqual(self.state.registration_calls, 1)

    def test_connection_lost_before_registration_remains_not_found(self) -> None:
        self.control({"registration": ["drop_before"]})
        with self.assertRaises((URLError, OSError)):
            self.post_form("/payment/rest/register.do", registration_fields())
        self.assertEqual(self.status(), {"errorCode": "6"})
        self.assertEqual(len(self.state.orders), 0)
        self.assertEqual(self.state.registration_calls, 1)

    def test_decline_and_expiry_have_distinct_action_codes(self) -> None:
        bank_id = self.post_form("/payment/rest/register.do", registration_fields())["orderId"]
        self.control({"action": "order", "bankOrderId": bank_id, "state": "declined"})
        declined = self.status(bank_id)
        self.assertEqual(declined["orderStatus"], 6)
        self.assertEqual(declined["paymentAmountInfo"]["paymentState"], "DECLINED")
        self.assertEqual(declined["actionCode"], -2006)
        for state in ("declined", "expired"):
            with self.subTest(state=state):
                if state == "expired":
                    self.control({"action": "order", "bankOrderId": bank_id, "state": state})
                request = Request(self.origin + "/pay?" + urlencode({"mdOrder": bank_id}), data=b"action=pay", method="POST")
                with self.assertRaises(HTTPError) as rejected:
                    self.opener.open(request, timeout=2)
                self.assertEqual(rejected.exception.code, 409)
                self.assertEqual(self.status(bank_id)["paymentAmountInfo"]["depositedAmount"], 0)
        expired = self.status(bank_id)
        self.assertEqual(expired["actionCode"], -2007)
        self.assertEqual(expired["paymentAmountInfo"]["depositedAmount"], 0)

    def test_control_requires_explicit_token_and_bad_settings_are_atomic(self) -> None:
        with self.assertRaises(HTTPError) as denied:
            self.opener.open(self.origin + "/__control", timeout=2)
        self.assertEqual(denied.exception.code, 403)
        self.control({"registration": ["lost_response"]})
        with self.assertRaises(HTTPError) as invalid:
            self.control({"registration": ["normal"], "smtp": ["invalid"]})
        self.assertEqual(invalid.exception.code, 400)
        self.assertEqual(self.state.registration_modes, ["lost_response"])

    def test_duplicate_registration_and_wrong_basket_cannot_create_extra_orders(self) -> None:
        self.post_form("/payment/rest/register.do", registration_fields())
        with self.assertRaises(HTTPError) as duplicate:
            self.post_form("/payment/rest/register.do", registration_fields())
        self.assertEqual(duplicate.exception.code, 400)
        fields = registration_fields()
        fields["orderNumber"] = "b" * 32
        fields["amount"] = "16000"
        with self.assertRaises(HTTPError) as invalid:
            self.post_form("/payment/rest/register.do", fields)
        self.assertEqual(invalid.exception.code, 400)
        self.assertEqual(len(self.state.orders), 1)

    def test_register_cannot_redirect_browser_outside_test_shop(self) -> None:
        fields = registration_fields()
        fields["returnUrl"] = "https://outside.example/payment"
        with self.assertRaises(HTTPError) as invalid:
            self.post_form("/payment/rest/register.do", fields)
        self.assertEqual(invalid.exception.code, 400)
        self.assertEqual(len(self.state.orders), 0)

    def test_status_network_failure_budget_does_not_erase_order(self) -> None:
        self.post_form("/payment/rest/register.do", registration_fields())
        self.control({"statusFailures": 1})
        with self.assertRaises(HTTPError) as unavailable:
            self.status()
        self.assertEqual(unavailable.exception.code, 503)
        self.assertEqual(self.status()["orderNumber"], MERCHANT_ID)

    def control_snapshot(self) -> dict[str, object]:
        request = Request(self.origin + "/__control", headers={"X-E2E-Control": CONTROL_TOKEN})
        with self.opener.open(request, timeout=2) as response:
            return json.load(response)

    def start_held_status(self) -> tuple[threading.Thread, list[object]]:
        outcome: list[object] = []

        def lookup() -> None:
            try:
                outcome.append(self.status())
            except Exception as error:
                outcome.append(error)

        thread = threading.Thread(target=lookup, daemon=True)
        thread.start()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if self.control_snapshot()["activeHeldStatus"] == 1:
                return thread, outcome
            time.sleep(0.005)
        self.fail("Actual status request did not reach its barrier")

    def test_status_barrier_leaves_control_available_and_is_one_shot(self) -> None:
        self.post_form("/payment/rest/register.do", registration_fields())
        self.control({"holdNextStatus": True})
        thread, outcome = self.start_held_status()
        try:
            self.assertEqual(outcome, [])
            snapshot = self.control_snapshot()
            self.assertEqual(snapshot["statusRequests"], 1)
            self.assertEqual(snapshot["blockedStatusRequests"], 1)
            self.assertFalse(snapshot["holdNextStatus"])
            # A real second socket request serves controls while status IO waits.
            self.control({"action": "release-status"})
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(outcome[0]["orderNumber"], MERCHANT_ID)
            self.assertEqual(self.control_snapshot()["activeHeldStatus"], 0)
            self.assertEqual(self.status()["orderNumber"], MERCHANT_ID)
            self.assertEqual(self.control_snapshot()["blockedStatusRequests"], 1)
        finally:
            self.state.release_status()
            thread.join(timeout=2)

    def test_configure_and_reset_release_old_barriers_without_negative_counter(self) -> None:
        for action in ("configure", "reset"):
            with self.subTest(action=action):
                self.control({"action": "reset"})
                self.post_form("/payment/rest/register.do", registration_fields())
                self.control({"holdNextStatus": True})
                thread, outcome = self.start_held_status()
                try:
                    self.control({"action": action})
                    thread.join(timeout=1)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(self.control_snapshot()["activeHeldStatus"], 0)
                    self.assertEqual(outcome[0]["errorCode"], "6" if action == "reset" else "0")
                finally:
                    self.state.release_status()
                    thread.join(timeout=2)

    def test_status_barrier_times_out_without_any_control_release(self) -> None:
        self.post_form("/payment/rest/register.do", registration_fields())
        self.control({"holdNextStatus": True})
        # Keep the real socket and Event wait, shortening only the fixed diagnostic
        # deadline so the unit suite need not spend ten seconds on this boundary.
        with patch.object(providers, "STATUS_HOLD_SECONDS", 0.05):
            began = time.monotonic()
            result = self.status()
            elapsed = time.monotonic() - began
        self.assertEqual(result["orderNumber"], MERCHANT_ID)
        self.assertGreaterEqual(elapsed, 0.04)
        self.assertLess(elapsed, 1)
        snapshot = self.control_snapshot()
        self.assertEqual(snapshot["blockedStatusRequests"], 1)
        self.assertEqual(snapshot["activeHeldStatus"], 0)


class CaptureTests(unittest.TestCase):
    def test_details_preserve_mime_and_binary_attachment(self) -> None:
        message = EmailMessage(policy=SMTP)
        message["Subject"] = "Билеты заказа 1/2"
        message["To"] = "buyer@example.test"
        message["Message-ID"] = "<e2e@example.test>"
        message.set_content("Контрольное письмо")
        png = b"\x89PNG\r\n\x1a\nexample"
        message.add_attachment(png, maintype="image", subtype="png", filename="ticket-1.png")
        raw = message.as_bytes()
        capture = providers.CapturedMessage(1, "sender@example.test", "buyer@example.test", raw, True)
        self.assertEqual(capture.metadata()["attachments"][0]["bytes"], len(png))
        details = capture.details()
        self.assertEqual(base64.b64decode(details["rawBase64"]), raw)
        self.assertEqual(base64.b64decode(details["attachments"][0]["base64"]), png)


class AppUpstreamHandler(BaseHTTPRequestHandler):
    """Actual socket peer recording one idempotent side effect before HTTP success."""

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _handle(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers), "body": raw})
        if self.command == "POST":
            data = json.loads(raw)
            if data.get("invalid"):
                status, result = 422, {"error": "actual_validation_failure"}
            else:
                request_id = data["requestId"]
                created = request_id not in self.server.orders
                if created:
                    self.server.orders[request_id] = {"orderRef": "same-committed-order"}
                status, result = (201 if created else 200), self.server.orders[request_id]
        elif self.command == "OPTIONS":
            status, result = 204, None
        elif self.path == "/api/public/sales/v1/orders/missing":
            status, result = 404, {"error": "actual_status_missing"}
        else:
            status, result = 200, {"status": "actual_upstream"}
        body = b"" if result is None else json.dumps(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", ""))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Upstream-Value", "not-a-proxy-response")
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle
    do_OPTIONS = _handle


class AppProxyNetworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), AppUpstreamHandler)
        self.upstream.requests = []
        self.upstream.orders = {}
        self.state = providers.ProviderState()
        self.proxy = providers.ProviderHTTPServer(
            ("127.0.0.1", 0), self.state, control_token=CONTROL_TOKEN, callback_url=None,
            app_address=("127.0.0.1", self.upstream.server_port),
        )
        self.threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (self.upstream, self.proxy)]
        for thread in self.threads:
            thread.start()
        self.origin = f"http://127.0.0.1:{self.proxy.server_port}"
        self.opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for server in (self.proxy, self.upstream):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=2)

    def request(self, path: str, *, data: dict[str, object] | None = None, method: str | None = None):
        raw = None if data is None else json.dumps(data).encode("utf-8")
        return self.opener.open(Request(
            self.origin + path, data=raw, method=method,
            headers={"Origin": "https://shop.test", "Authorization": "Bearer actual-forwarded-token", "Content-Type": "application/json"},
        ), timeout=2)

    def test_response_loss_happens_after_upstream_side_effect_and_replay_is_real(self) -> None:
        self.state.configure({"reserveResponses": ["lost_response"]})
        path = "/__app/api/public/sales/v1/event-key/orders"
        with self.assertRaises((URLError, OSError)):
            self.request(path, data={"requestId": "unchanged-intent"})
        self.assertEqual(self.upstream.orders, {"unchanged-intent": {"orderRef": "same-committed-order"}})
        self.assertEqual(self.state.snapshot()["appResponsesDropped"], 1)
        with self.request(path, data={"requestId": "unchanged-intent"}) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"orderRef": "same-committed-order"})
            self.assertEqual(response.headers["X-Upstream-Value"], "not-a-proxy-response")
        self.assertEqual(len(self.upstream.orders), 1)
        self.assertEqual(len(self.upstream.requests), 2)
        self.assertEqual(self.state.snapshot()["appReservePosts"], 2)
        self.assertEqual(self.upstream.requests[0]["headers"]["Authorization"], "Bearer actual-forwarded-token")
        self.assertEqual(self.upstream.requests[0]["headers"]["Origin"], "https://shop.test")
        self.assertEqual(self.upstream.requests[0]["headers"]["Host"], "shop.test")
        self.assertEqual(self.upstream.requests[0]["body"], self.upstream.requests[1]["body"])

    def test_unsuccessful_upstream_response_keeps_fault_armed_and_passes_status(self) -> None:
        self.state.configure({"reserveResponses": ["lost_response"]})
        path = "/__app/api/public/sales/v1/event-key/orders"
        with self.assertRaises(HTTPError) as validation:
            self.request(path, data={"invalid": True})
        self.assertEqual(validation.exception.code, 422)
        self.assertEqual(json.load(validation.exception), {"error": "actual_validation_failure"})
        self.assertEqual(self.state.reserve_response_modes, ["lost_response"])
        with self.assertRaises((URLError, OSError)):
            self.request(path, data={"requestId": "committed-after-error"})
        self.assertEqual(len(self.upstream.orders), 1)
        self.assertEqual(self.state.snapshot()["appResponsesDropped"], 1)

    def test_get_and_preflight_preserve_actual_headers_status_and_query(self) -> None:
        path = "/__app/api/public/sales/v1/orders/order-ref?probe=1"
        with self.request(path) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "https://shop.test")
            self.assertEqual(json.load(response), {"status": "actual_upstream"})
        with self.request(path, method="OPTIONS") as response:
            self.assertEqual(response.status, 204)
            self.assertEqual(response.read(), b"")
        self.assertEqual([request["method"] for request in self.upstream.requests], ["GET", "OPTIONS"])
        self.assertEqual(self.upstream.requests[0]["path"], "/api/public/sales/v1/orders/order-ref?probe=1")
        self.assertEqual(self.state.snapshot()["appReservePosts"], 0)

    def test_status_response_loss_is_one_actual_read_and_retry_without_consuming_other_responses(self) -> None:
        self.state.configure({"statusResponses": ["lost_response"], "reserveResponses": ["lost_response"]})
        with self.request("/__app/api/public/sales/v1/event-key/quotes") as other:
            self.assertEqual(other.status, 200)
            self.assertEqual(json.load(other), {"status": "actual_upstream"})
        with self.assertRaises(HTTPError) as missing:
            self.request("/__app/api/public/sales/v1/orders/missing")
        self.assertEqual(missing.exception.code, 404)
        self.assertEqual(json.load(missing.exception), {"error": "actual_status_missing"})
        self.assertEqual(self.state.status_response_modes, ["lost_response"])
        path = "/__app/api/public/sales/v1/orders/order-ref"
        with self.assertRaises((URLError, OSError)):
            self.request(path)
        self.assertEqual(self.upstream.requests[-1]["path"], "/api/public/sales/v1/orders/order-ref")
        with self.request(path) as retried:
            self.assertEqual(retried.status, 200)
            self.assertEqual(json.load(retried), {"status": "actual_upstream"})
            self.assertEqual(retried.headers["X-Upstream-Value"], "not-a-proxy-response")
        snapshot = self.state.snapshot()
        self.assertEqual(snapshot["appStatusGets"], 3)
        self.assertEqual(snapshot["appStatusResponsesDropped"], 1)
        self.assertEqual(snapshot["appResponsesDropped"], 1)
        self.assertEqual(snapshot["appReservePosts"], 0)
        self.assertEqual(len(self.upstream.requests), 4)
        self.assertEqual(self.upstream.orders, {})
        self.assertEqual(self.state.reserve_response_modes, ["lost_response"])
        self.assertEqual(self.state.status_response_modes, [])
        self.state.configure({"statusResponses": ["lost_response"]})
        self.state.configure({})
        self.assertEqual(self.state.status_response_modes, [])

    def test_proxy_rejects_path_escape_and_oversized_input_before_upstream(self) -> None:
        paths = (
            "/__app/api/public/sales/v1/../../admin",
            "/__app/api/public/sales/v1/%2e%2e/health",
            "/__app/http://outside.example/api/public/sales/v1/event/orders",
        )
        for path in paths:
            with self.subTest(path=path), self.assertRaises(HTTPError) as rejected:
                self.request(path, data={"requestId": "must-not-run"})
            self.assertEqual(rejected.exception.code, 400)
        with self.assertRaises(HTTPError) as oversized:
            self.request("/__app/api/public/sales/v1/event/orders", data={"requestId": "must-not-run", "padding": "x" * 65536})
        self.assertEqual(oversized.exception.code, 400)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(self.state.snapshot()["appProxyRequests"], 0)


@unittest.skipUnless(os.environ.get("E2E_TEST_CERT_DIR"), "Set E2E_TEST_CERT_DIR to the isolated harness TLS certificate directory")
class SMTPNetworkTests(unittest.TestCase):
    def setUp(self) -> None:
        cert_dir = Path(os.environ["E2E_TEST_CERT_DIR"])
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_dir / "server.pem", cert_dir / "server.key")
        self.client_context = ssl.create_default_context(cafile=str(cert_dir / "ca.pem"))
        self.state = providers.ProviderState()
        self.server = providers.SMTPServer(("127.0.0.1", 0), self.state, context, username="e2e-smtp", password="e2e-password")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def connect(self) -> smtplib.SMTP:
        raw = socket.create_connection(self.server.server_address, timeout=2)
        connection = smtplib.SMTP(timeout=2)
        connection.sock = self.client_context.wrap_socket(raw, server_hostname="mail.test")
        connection.file = None
        self.assertEqual(connection.getreply()[0], 220)
        connection.ehlo()
        connection.login("e2e-smtp", "e2e-password")
        return connection

    def test_tls_auth_and_data_acceptance_capture_exact_message(self) -> None:
        message = b"From: sender@example.test\r\nTo: buyer@example.test\r\nSubject: Test\r\n\r\n.test\r\n"
        connection = self.connect()
        try:
            self.assertEqual(connection.sendmail("sender@example.test", ["buyer@example.test"], message), {})
        finally:
            connection.close()
        with self.state.lock:
            self.assertEqual(self.state.smtp_attempts, 1)
            self.assertEqual(self.state.messages[0].raw, message)
            self.assertTrue(self.state.messages[0].acknowledged)

    def test_lost_data_ack_captures_delivery_before_retry(self) -> None:
        self.state.configure({"smtp": ["lost_response"]})
        connection = self.connect()
        message = b"From: sender@example.test\r\nTo: buyer@example.test\r\nSubject: Unknown\r\n\r\nBody\r\n"
        try:
            with self.assertRaises(smtplib.SMTPServerDisconnected):
                connection.sendmail("sender@example.test", ["buyer@example.test"], message)
        finally:
            connection.close()
        self.assertEqual(len(self.state.messages), 1)
        self.assertFalse(self.state.messages[0].acknowledged)
        retry = self.connect()
        try:
            retry.sendmail("sender@example.test", ["buyer@example.test"], message)
        finally:
            retry.close()
        with self.state.lock:
            self.assertEqual(len(self.state.messages), 2)
            self.assertTrue(self.state.messages[1].acknowledged)


if __name__ == "__main__":
    unittest.main()
