from __future__ import annotations

from typing import TypeVar

from bafser import JsonOpt, PublicError, RequestPolicy, TJson, doc_api, get_json, request_policy
from flask import Blueprint, Response, jsonify, request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

from data import sales_commands
from data.sales_config import get_sales_config
from data.sales_contracts import CartItemJson, CartJson, OrderData, OrderJson, OrderStatusData, QuoteData
from utils.sales_rate_limit import SalesRateLimitError, check_sales_rate_limit

bp = Blueprint("public_sales", __name__)
_PREFIX = "/api/public/sales/v1"
_POLICY = RequestPolicy(max_content_length=64 * 1024, authenticate=False, log_body=False, log_query=False)
_CartJson = TypeVar("_CartJson", bound=CartJson)
_CART_DOC = TJson["buyerEmail", str, "items", list[CartItemJson], "promoCode", JsonOpt[str]]
_ORDER_DOC = TJson["buyerEmail", str, "items", list[CartItemJson], "promoCode", JsonOpt[str], "requestId", str, "accessToken", str, "quoteHash", str]


@bp.before_request
def _check_origin():
    config = get_sales_config()
    if config.public_origin is None:
        raise PublicError("Онлайн-продажа не настроена", code="sales_unavailable", status=503)
    origin = request.headers.get("Origin")
    same_origin_status = origin is None and request.method == "GET" and request.endpoint == "public_sales.order_status"
    if not same_origin_status and origin != config.public_origin:
        raise PublicError("Недопустимый источник запроса", code="origin_not_allowed", status=403)
    if request.method == "OPTIONS":
        requested_method = request.headers.get("Access-Control-Request-Method")
        allowed = "GET" if request.endpoint == "public_sales.order_status" else "POST"
        if requested_method != allowed:
            raise PublicError("Недопустимый метод запроса", status=403)
        requested_headers = {value.strip().lower() for value in request.headers.get("Access-Control-Request-Headers", "").split(",") if value.strip()}
        if not requested_headers.issubset({"content-type", "authorization"}):
            raise PublicError("Недопустимые заголовки запроса", status=403)
        return Response(status=204)


@bp.after_request
def _private_response(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.vary.add("Origin")
    config = get_sales_config()
    if config.public_origin is not None and request.headers.get("Origin") == config.public_origin:
        response.headers["Access-Control-Allow-Origin"] = config.public_origin
        if request.method == "OPTIONS":
            response.headers["Access-Control-Allow-Methods"] = "GET, POST"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
            response.headers["Access-Control-Max-Age"] = "600"
    return response


@bp.errorhandler(SalesRateLimitError)
def _rate_error(error: SalesRateLimitError):
    return jsonify(error.get_dict()), 429, {"Retry-After": str(error.retry_after)}


def _parse(schema: type[_CartJson]) -> _CartJson:
    if not request.is_json:
        raise UnsupportedMediaType()
    try:
        # Reuse JsonObj validation but never expose unknown submitted keys in an error.
        body, is_json = get_json(request)
        if not is_json or not isinstance(body, dict):
            raise ValueError("JSON object required")
        value = schema.new(body)
        if value.validate() is not None:
            raise ValueError("Invalid order DTO")
        return value
    except (BadRequest, ValueError, TypeError):
        raise PublicError("Некорректные данные заказа", code="invalid_order_input") from None


@bp.post(_PREFIX + "/<sale_key>/quotes")
@doc_api(req=_CART_DOC, res=QuoteData, desc="Рассчитать онлайн-заказ без бронирования")
@request_policy(_POLICY)
def quote(sale_key: str):
    config = get_sales_config()
    check_sales_rate_limit("quotes", config.quote_rate)
    data = _parse(CartJson)
    return jsonify(sales_commands.quote_cart(sale_key, data.to_input(config.max_tickets), config=config))


@bp.post(_PREFIX + "/<sale_key>/orders")
@doc_api(req=_ORDER_DOC, res=OrderData, desc="Атомарно забронировать онлайн-заказ")
@request_policy(_POLICY)
def create_order(sale_key: str):
    config = get_sales_config()
    check_sales_rate_limit("orders", config.order_rate)
    data = _parse(OrderJson)
    # A historical immutable intent must survive a later reduction of the cart limit.
    result = sales_commands.reserve_order_result(sale_key, data.to_intent(None), config=config)
    return jsonify(result.order), 201 if result.created else 200


@bp.get(_PREFIX + "/orders/<order_ref>")
@doc_api(res=OrderStatusData, desc="Получить состояние онлайн-заказа по секрету браузера")
@request_policy(_POLICY)
def order_status(order_ref: str):
    config = get_sales_config()
    check_sales_rate_limit("status", config.status_rate)
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer ") or len(authorization) != 71:
        raise PublicError("Заказ не найден", code="order_not_found", status=404)
    return jsonify(sales_commands.get_order_status(order_ref, authorization[7:], config=config))
