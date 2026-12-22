"""Canonical sales inputs for concise integration fixtures."""

from collections.abc import Sequence

from services.sales.contracts import CartItemJson, CartJson


def make_visitor(client_id: str, type_id: int, name: str, link: str = "") -> CartItemJson:
    return CartItemJson(clientItemId=client_id, typeId=type_id, personName=name, personLink=link)


def make_cart(email: str, items: Sequence[CartItemJson], promo: str = "") -> CartJson:
    return CartJson(buyerEmail=email, items=list(items), promoCode=promo)
