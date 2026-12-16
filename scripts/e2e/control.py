"""Private stand controls; nginx never publishes this listener."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection, HTTPException
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Lock
import time

from app import app, parse_reservation_seconds

_worker: subprocess.Popen[bytes] | None = None
_worker_lock = Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def reply(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return hmac.compare_digest(
            self.headers.get("X-E2E-Control", "").encode("utf-8"), os.environ["E2E_CONTROL_TOKEN"].encode("utf-8"),
        )

    def reservation(self):
        """Forward to the real app process; changing this controller's config would do nothing."""
        length = self.headers.get("Content-Length", "")
        if (
            len(self.headers.get_all("Content-Length", [])) != 1
            or not length.isascii() or not length.isdecimal() or len(length) > 3 or not 0 < int(length) <= 128
            or self.headers.get_content_type() != "application/json"
            or len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get("Transfer-Encoding") is not None
        ):
            return self.reply({"error": "invalid_reservation_control"}, 400)
        try:
            self.connection.settimeout(5)
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise ValueError("Incomplete reservation control")
            seconds = parse_reservation_seconds(raw)
        except (OSError, ValueError, UnicodeError):
            return self.reply({"error": "invalid_reservation_control"}, 400)
        connection = HTTPConnection("app", 8000, timeout=5)
        try:
            connection.request("POST", "/__e2e/reservation-seconds", body=raw, headers={
                "Content-Type": "application/json", "X-E2E-Control": os.environ["E2E_CONTROL_TOKEN"],
            })
            response = connection.getresponse()
            if response.status != 200:
                return self.reply({"error": "app_reservation_rejected"}, response.status)
            actual = response.read(129)
            applied_seconds = parse_reservation_seconds(actual)
            if response.headers.get_content_type() != "application/json" or applied_seconds != seconds:
                raise ValueError("Unexpected app reservation control response")
        except (OSError, HTTPException, ValueError, UnicodeError):
            return self.reply({"error": "app_reservation_unavailable"}, 502)
        finally:
            connection.close()
        return self.reply({"seconds": applied_seconds})

    def do_GET(self):
        if not self.allowed():
            return self.reply({"error": "forbidden"}, 403)
        if self.path == "/worker":
            with _worker_lock:
                return self.reply({"running": _worker is not None and _worker.poll() is None})
        if self.path != "/facts":
            return self.reply({"error": "not_found"}, 404)
        from bafser import db_session
        from data.sales.delivery import DeliveryPart
        from data.sales.order import Order, OrderItem
        from data.sales.payment import PaymentAttempt
        from data.sales.jobs import BackgroundJob
        from data.ticket import Ticket

        with app.app_context(), db_session.create_session() as session:
            orders = [{
                "id": row.id, "reference": row.publicRef, "total": row.total,
                "paymentState": row.paymentState.value, "fulfillmentState": row.fulfillmentState.value,
                "reservationState": row.reservationState.value, "deliveryState": row.deliveryState.value,
                "attentionCode": row.attentionCode,
            } for row in session.query(Order).order_by(Order.id)]
            tickets = [{"id": row.id, "code": row.code, "personName": row.personName, "price": row.price,
                        "orderItemId": row.orderItemId, "deleted": row.deleted} for row in session.query(Ticket)]
            jobs = [{"id": row.id, "kind": row.kind.value, "referenceId": row.referenceId, "state": row.state.value,
                     "runAfter": row.runAfter.isoformat() + "Z", "attempts": row.attempts,
                     "lastErrorCode": row.lastErrorCode, "lastDurationMs": row.lastDurationMs,
                     "leaseUntil": row.leaseUntil.isoformat() + "Z" if row.leaseUntil is not None else None,
                     "leasedTokenPresent": row.leaseToken is not None} for row in session.query(BackgroundJob)]
            parts = [{
                "id": row.id, "orderId": row.orderId, "batchNumber": row.batchNumber,
                "partNumber": row.partNumber, "partCount": row.partCount, "state": row.state.value,
                "runAfter": row.runAfter.isoformat() + "Z", "attempts": row.attempts, "lastErrorCode": row.lastErrorCode,
                "leaseUntil": row.leaseUntil.isoformat() + "Z" if row.leaseUntil is not None else None,
                "leasedTokenPresent": row.leaseToken is not None,
            } for row in session.query(DeliveryPart).order_by(DeliveryPart.id)]
            self.reply({"orders": orders, "tickets": tickets, "items": session.query(OrderItem).count(),
                        "attempts": session.query(PaymentAttempt).count(), "jobs": jobs, "parts": parts})

    def do_POST(self):
        global _worker

        if not self.allowed():
            return self.reply({"error": "forbidden"}, 403)
        if self.path == "/reservation":
            return self.reservation()
        if self.path == "/worker/start":
            with _worker_lock:
                if _worker is not None and _worker.poll() is None:
                    return self.reply({"error": "worker_running"}, 409)
                with Path("/artifacts/worker-crash.log").open("ab") as output:
                    _worker = subprocess.Popen([sys.executable, "/e2e/app.py", "worker"], stdout=output, stderr=subprocess.STDOUT)
                return self.reply({"started": True})
        if self.path == "/worker/stop":
            with _worker_lock:
                if _worker is None or _worker.poll() is not None:
                    return self.reply({"stopped": False})
                # The caller supplies no PID: only this service's child is killed.
                _worker.kill()
                _worker.wait(timeout=5)
                return self.reply({"stopped": True})
        if self.path != "/worker":
            return self.reply({"error": "not_found"}, 404)
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 1024:
            return self.reply({"error": "size"}, 400)
        try:
            rounds = json.loads(self.rfile.read(length) or b"{} ").get("rounds", 1)
            if type(rounds) is not int or not 1 <= rounds <= 8:
                raise ValueError("rounds")
        except (ValueError, TypeError):
            return self.reply({"error": "invalid"}, 400)
        reports = []
        for index in range(rounds):
            if index:
                time.sleep(1)
            result = subprocess.run([sys.executable, "/e2e/app.py", "worker"], capture_output=True, text=True, timeout=30, check=False)
            if result.returncode:
                print(result.stdout, result.stderr, flush=True)
                return self.reply({"error": "worker_failed"}, 500)
            reports.append(result.stdout.splitlines()[-1] if result.stdout else "")
        self.reply({"reports": reports})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8001), Handler).serve_forever()
