"""Untrusted reconciliation hints; the merchant's actual callback wire format is a separate gate."""

from bafser import JsonObj, RequestPolicy, TJson, doc_api, request_policy
from flask import Blueprint, Response, jsonify

from data.payment_commands import signal_payment
from data.sales_config import get_sales_config
from utils.sales_http import parse_sales_json
from utils.sales_rate_limit import SalesRateLimitError, check_sales_rate_limit

bp = Blueprint("payment_notifications", __name__)


class NotificationJson(JsonObj):
    bankOrderId: str = JsonObj.field(min_length=1, max_length=128, pattern=r"[A-Za-z0-9_-]{1,128}")


@bp.errorhandler(SalesRateLimitError)
def _rate_error(error: SalesRateLimitError):
    return jsonify(error.get_dict()), 429, {"Retry-After": str(error.retry_after)}


@bp.after_request
def _private_response(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@bp.post("/api/public/sales/v1/payment-notifications")
@doc_api(req=TJson["bankOrderId", str], desc="Сохранить подсказку о проверке известной платёжной операции")
@request_policy(RequestPolicy(max_content_length=8 * 1024, authenticate=False, log_body=False, log_query=False))
def notification():
    check_sales_rate_limit("payment_notifications", get_sales_config().callback_rate)
    data = parse_sales_json(NotificationJson)
    signal_payment(data.bankOrderId)
    # Unknown identities get the same reply and never cause a bank request.
    return Response(status=202)
