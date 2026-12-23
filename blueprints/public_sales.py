from __future__ import annotations

import logging

from bafser import CorsPolicy, JsonObj, PublicError, RequestPolicy, doc_api, request_policy
from flask import Blueprint, jsonify

from services.sales import orders as sales_commands
from services.sales.config import get_sales_config
from services.sales.contracts import CartJson, OrderData, OrderJson, OrderStatusData, QuoteData
from services.sales.http import check_sales_rate_limit, get_order_bearer, log_sales_rejection, parse_sales_json
from services.sales.payments import PaymentData, check_order_payment, get_sales_gateway, start_order_payment
from services.sales.ticket_files import with_ticket_files

bp = Blueprint("public_sales", __name__)
bp.after_request(log_sales_rejection)
_PREFIX = "/api/public/sales/v1"


def _public_origins() -> tuple[str, ...]:
    origin = get_sales_config().public_origin
    if origin is None:
        raise PublicError("Онлайн-продажа не настроена", code="sales_unavailable", status=503)
    return (origin,)


request_policy(
    RequestPolicy(
        max_content_length=64 * 1024,
        authenticate=False,
        log_body=False,
        log_query=False,
        cors=CorsPolicy(origins=_public_origins, headers=("Content-Type", "Authorization")),
        cache_control="private, no-store",
        nosniff=True,
    )
)(bp)


class PaymentJson(JsonObj):
    requestId: str = JsonObj.field(min_length=36, max_length=36)
    resume: bool = JsonObj.field(default=False)
    retryAttempt: int = JsonObj.field(default=0)


@bp.post(_PREFIX + "/<sale_key>/quotes")
@doc_api(req=CartJson, res=QuoteData, desc="Рассчитать онлайн-заказ без бронирования")
def quote(sale_key: str):
    config = get_sales_config()
    check_sales_rate_limit("quotes", config.quote_rate)
    data = parse_sales_json(CartJson)
    result = sales_commands.quote_cart(sale_key, data, config=config)
    logging.info("sales_quote tickets=%s total=%s discounted=%s", len(result["items"]), result["total"], result["discountedCount"])
    return jsonify(result)


@bp.post(_PREFIX + "/<sale_key>/orders")
@doc_api(req=OrderJson, res=OrderData, desc="Атомарно забронировать онлайн-заказ")
def create_order(sale_key: str):
    config = get_sales_config()
    check_sales_rate_limit("orders", config.order_rate)
    data = parse_sales_json(OrderJson)
    # A historical immutable intent must survive a later reduction of the cart limit.
    result = sales_commands.reserve_order_result(sale_key, data.to_intent(None), config=config)
    logging.info(
        "sales_order order_id=%s created=%s tickets=%s total=%s",
        int(result.order["orderNumber"]), result.created, len(result.order["items"]), result.order["total"],
    )
    return jsonify(result.order), 201 if result.created else 200


@bp.get(_PREFIX + "/orders/<order_ref>")
@doc_api(res=OrderStatusData, desc="Получить состояние онлайн-заказа по секрету браузера")
@request_policy(RequestPolicy(cors=CorsPolicy(origins=_public_origins, headers=("Content-Type", "Authorization"), allow_missing_origin=True)))
def order_status(order_ref: str):
    config = get_sales_config()
    check_sales_rate_limit("status", config.status_rate)
    return jsonify(with_ticket_files(sales_commands.get_order_status(order_ref, get_order_bearer()), config))


@bp.post(_PREFIX + "/orders/<order_ref>/payment-check")
@doc_api(res=OrderStatusData, desc="Сверить оплату заказа без регистрации платежа")
def verify_payment(order_ref: str):
    config = get_sales_config()
    check_sales_rate_limit("payment_checks", config.payment_rate)
    status = check_order_payment(order_ref, get_order_bearer(), gateway=get_sales_gateway())
    return jsonify(with_ticket_files(status, config))


@bp.post(_PREFIX + "/orders/<order_ref>/payment")
@doc_api(req=PaymentJson, res=PaymentData, desc="Начать оплату неизменённого онлайн-заказа")
def start_payment(order_ref: str):
    config = get_sales_config()
    check_sales_rate_limit("payments", config.payment_rate)
    token = get_order_bearer()
    data = parse_sales_json(PaymentJson)
    result = start_order_payment(
        order_ref, token, data.requestId, gateway=get_sales_gateway(), resume=data.resume, retry_attempt=data.retryAttempt,
    )
    terminal = result["paymentState"] in ("paid", "closed")
    return jsonify(result), 200 if result["paymentUrl"] is not None or terminal else 202
