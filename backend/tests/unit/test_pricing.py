from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest
from bafser import Constants

from services.sales.pricing import DiscountTerms, PriceInput, calculate_prices


PERCENT = DiscountTerms(1, "Лето-25", "percent", 25, 1)
FIXED = DiscountTerms(2, "FIXED", "fixed", 100, 1)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    """Override the shared database reset: pricing requires no application or DB."""
    return None


def test_percent_rounds_half_up_and_keeps_a_positive_final_price():
    result = calculate_prices(
        [PriceInput("half", 1, 750), PriceInput("below", 1, 749), PriceInput("one-ruble", 1, 1)],
        PERCENT,
        3,
    )

    assert [(item.discountAmount, item.finalPrice) for item in result.items] == [(188, 562), (187, 562), (0, 1)]
    assert result.total == 1125
    assert result.discountedCount == 2
    assert result.items[2].appliedPromo is None


@pytest.mark.parametrize("promo", [replace(PERCENT, value=100), replace(FIXED, value=Constants.INT32_MAX + 1)])
def test_discount_is_capped_per_ticket_and_zero_savings_do_not_use_the_promo(promo: DiscountTerms):
    result = calculate_prices([PriceInput("minimum", 1, 1), PriceInput("discounted", 1, 2)], promo, 1)

    assert [(item.discountAmount, item.finalPrice) for item in result.items] == [(0, 1), (1, 1)]
    assert result.total == 2
    assert result.discountedCount == 1
    assert not result.promo_limited
    assert result.items[0].appliedPromo is None
    assert result.items[1].appliedPromo == promo


def test_partial_promo_uses_actual_savings_then_cart_order_and_preserves_output_order():
    # The first three prices all save 100; the minimum-price ticket saves nothing.
    items = [
        PriceInput("first-tie", 1, 101),
        PriceInput("second-tie", 2, 500),
        PriceInput("third-tie", 2, 900),
        PriceInput("small", 1, 50),
        PriceInput("minimum", 1, 1),
    ]
    result = calculate_prices(items, FIXED, 2)

    assert [item.clientItemId for item in result.items] == [item.clientItemId for item in items]
    assert [item.discountAmount for item in result.items] == [100, 100, 0, 0, 0]
    assert [item.appliedPromo for item in result.items] == [FIXED, FIXED, None, None, None]
    assert result.discountedCount == 2
    assert result.total == 1352
    assert result.promo_limited


def test_partial_percent_promo_selects_greatest_savings_before_original_order():
    result = calculate_prices(
        [PriceInput("small", 1, 100), PriceInput("largest", 2, 800), PriceInput("middle", 1, 400)],
        PERCENT,
        1,
    )

    assert [item.discountAmount for item in result.items] == [0, 200, 0]
    assert result.total == 1100


def test_no_available_uses_or_zero_savings_leave_no_applied_promo():
    items = [PriceInput("one", 1, 1), PriceInput("two", 1, 2)]
    no_promo = calculate_prices(items)
    no_uses = calculate_prices(items, FIXED, 0)
    rounded_to_zero = calculate_prices(items, replace(PERCENT, value=1), 2)

    assert no_promo == no_uses == rounded_to_zero
    assert no_promo.total == 3
    assert no_promo.discountedCount == 0
    assert all(item.appliedPromo is None for item in no_promo.items)


def test_maximum_integer_prices_are_exact_and_total_can_exceed_int32():
    items = [PriceInput("first", Constants.INT32_MAX, Constants.INT32_MAX), PriceInput("second", 1, Constants.INT32_MAX)]
    full_price = calculate_prices(items)
    discounted = calculate_prices(items, replace(PERCENT, value=50), 2)

    assert full_price.total == 4_294_967_294
    assert [item.discountAmount for item in discounted.items] == [1_073_741_824, 1_073_741_824]
    assert [item.finalPrice for item in discounted.items] == [1_073_741_823, 1_073_741_823]
    assert discounted.total == 2_147_483_646


def test_results_are_immutable_snapshots_and_inputs_are_not_reordered():
    items = [PriceInput("small", 1, 100), PriceInput("large", 2, 800)]
    original = items.copy()
    result = calculate_prices(items, PERCENT, 1)

    assert items == original
    assert isinstance(result.items, tuple)
    items.clear()
    assert len(result.items) == 2
    for value, field, replacement in (
        (original[0], "basePrice", 200),
        (PERCENT, "value", 50),
        (result.items[0], "finalPrice", 0),
        (result, "total", 0),
    ):
        with pytest.raises(FrozenInstanceError):
            setattr(value, field, replacement)


def test_quote_hash_tracks_applied_financial_facts_and_ignores_unused_availability():
    items = [PriceInput("first", 1, 200), PriceInput("second", 2, 100)]
    result = calculate_prices(items, FIXED, 2)

    assert len(result.quoteHash) == 64
    assert int(result.quoteHash, 16) >= 0
    assert result == calculate_prices(tuple(items), replace(FIXED), 2)
    assert result.quoteHash == calculate_prices(items, FIXED, 1000).quoteHash
    assert result.quoteHash != calculate_prices(items, FIXED, 1).quoteHash
    assert result.quoteHash != calculate_prices([replace(items[0], basePrice=201), items[1]], FIXED, 2).quoteHash
    assert result.quoteHash != calculate_prices([replace(items[0], typeId=3), items[1]], FIXED, 2).quoteHash
    assert result.quoteHash != calculate_prices([replace(items[0], clientItemId="other"), items[1]], FIXED, 2).quoteHash
    assert result.quoteHash != calculate_prices(list(reversed(items)), FIXED, 2).quoteHash


@pytest.mark.parametrize("change", [{"promoId": 3}, {"code": "RENAMED"}, {"kind": "percent", "value": 100}, {"value": 101}, {"version": 2}])
def test_applied_terms_change_hash_even_when_the_final_price_stays_the_same(change: dict[str, str | int]):
    items = [PriceInput("capped", 1, 50)]
    original = calculate_prices(items, FIXED, 1)
    changed = calculate_prices(items, replace(FIXED, **change), 1)

    assert original.total == changed.total == 1
    assert original.items[0].discountAmount == changed.items[0].discountAmount == 49
    assert original.quoteHash != changed.quoteHash


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, "100", None, Constants.INT32_MAX + 1])
def test_invalid_base_prices_are_rejected(value: object):
    with pytest.raises(ValueError, match="basePrice"):
        calculate_prices([PriceInput("invalid", 1, value)])


@pytest.mark.parametrize("kind,value", [
    ("percent", True), ("percent", 0), ("percent", 101), ("percent", 1.0),
    ("fixed", 0), ("fixed", -1), ("fixed", "1"),
])
def test_invalid_discount_values_are_rejected_even_when_no_uses_are_available(kind: str, value: object):
    with pytest.raises(ValueError, match="value"):
        calculate_prices([PriceInput("valid", 1, 100)], replace(FIXED, kind=kind, value=value), 0)


@pytest.mark.parametrize("change", [
    {"promoId": True}, {"promoId": 0}, {"version": 0}, {"version": 1.0},
    {"code": ""}, {"code": None}, {"kind": "other"},
])
def test_invalid_promo_snapshots_are_rejected(change: dict[str, object]):
    with pytest.raises(ValueError):
        calculate_prices([PriceInput("valid", 1, 100)], replace(FIXED, **change), 1)


@pytest.mark.parametrize("uses", [-1, True, 1.0, "1", None])
def test_available_uses_must_be_nonnegative_integers(uses: object):
    with pytest.raises(ValueError, match="available_uses"):
        calculate_prices([PriceInput("valid", 1, 100)], FIXED, uses)


@pytest.mark.parametrize("maximum", [0, -1, True, 1.0, None])
def test_cart_limit_must_be_a_positive_integer(maximum: object):
    with pytest.raises(ValueError, match="max_items"):
        calculate_prices([PriceInput("valid", 1, 100)], max_items=maximum)


def test_empty_oversized_and_duplicate_carts_are_rejected():
    with pytest.raises(ValueError, match="1..20"):
        calculate_prices([])
    with pytest.raises(ValueError, match="1..20"):
        calculate_prices([PriceInput(str(index), 1, 100) for index in range(21)])
    with pytest.raises(ValueError, match="unique"):
        calculate_prices([PriceInput("same", 1, 100), PriceInput("same", 2, 100)])
    with pytest.raises(ValueError, match="1..1"):
        calculate_prices([PriceInput("one", 1, 100), PriceInput("two", 1, 100)], max_items=1)

    assert len(calculate_prices([PriceInput(str(index), 1, 100) for index in range(20)]).items) == 20
    assert len(calculate_prices([PriceInput(str(index), 1, 100) for index in range(21)], max_items=21).items) == 21


@pytest.mark.parametrize("item", [
    PriceInput("", 1, 100), PriceInput(None, 1, 100),
    PriceInput("valid", True, 100), PriceInput("valid", 0, 100), object(),
])
def test_invalid_cart_positions_are_rejected(item: object):
    with pytest.raises(ValueError):
        calculate_prices([item])


def test_invalid_container_and_promo_types_raise_value_error():
    with pytest.raises(ValueError, match="items"):
        calculate_prices(None)
    with pytest.raises(ValueError, match="promo"):
        calculate_prices([PriceInput("valid", 1, 100)], object(), 1)
