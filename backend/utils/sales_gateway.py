from typing import cast

from bafser import PublicError
from flask import current_app

from data.payment_gateway import PaymentGateway


def get_sales_gateway() -> PaymentGateway:
    """Only deployment-owned code can supply a gateway; requests cannot choose it."""
    gateway = current_app.extensions.get("sales_gateway")
    if gateway is None or getattr(gateway, "testing_only", True) and not current_app.testing:
        raise PublicError("Онлайн-оплата не настроена", code="payment_unavailable", status=503)
    return cast(PaymentGateway, gateway)
