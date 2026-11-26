from typing import TypeVar

from bafser import JsonObj, PublicError, get_json
from flask import request
from werkzeug.exceptions import BadRequest, UnsupportedMediaType

_Input = TypeVar("_Input", bound=JsonObj)


def parse_sales_json(schema: type[_Input]) -> _Input:
    """Use existing DTO validation without echoing submitted keys or private values."""
    if not request.is_json:
        raise UnsupportedMediaType()
    try:
        body, is_json = get_json(request)
        if not is_json or not isinstance(body, dict):
            raise ValueError("JSON object required")
        value = schema.new(body)
        if JsonObj.validate(value) is not None:
            raise ValueError("Invalid sales DTO")
        return value
    except (BadRequest, ValueError, TypeError):
        raise PublicError("Некорректные данные заказа", code="invalid_order_input") from None


def get_order_bearer() -> str:
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer ") or len(authorization) != 71:
        raise PublicError("Заказ не найден", code="order_not_found", status=404)
    return authorization[7:]
