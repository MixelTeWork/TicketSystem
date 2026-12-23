"""Bank callbacks schedule reconciliation with the bank API."""

import logging

from bafser import PublicError, RequestPolicy, doc_api, request_policy
from flask import Blueprint, Response, request

from services.sales.config import get_sales_config
from services.sales.gateway import valid_bank_id
from services.sales.http import check_sales_rate_limit, log_sales_rejection
from services.sales.payments import signal_payment

bp = Blueprint("payment_notifications", __name__)
bp.after_request(log_sales_rejection)
request_policy(
    RequestPolicy(authenticate=False, log_body=False, log_query=False, cache_control="private, no-store", nosniff=True)
)(bp)


@bp.get("/api/public/sales/v1/payment-notifications")
@doc_api(desc="Поставить проверку платежа в очередь по уведомлению Альфа-Банка")
def alfa_notification():
    if request.method == "HEAD":
        return Response(status=200)
    check_sales_rate_limit("payment_notifications", get_sales_config().callback_rate)
    bank_ids = request.args.getlist("mdOrder")
    if len(bank_ids) != 1 or not valid_bank_id(bank_ids[0]):
        logging.info("sales_bank_notification invalid_mdOrder count=%s", len(bank_ids))
        raise PublicError("Некорректное уведомление об оплате", code="invalid_payment_notification")
    signal_payment(bank_ids[0])
    return Response(status=200)
