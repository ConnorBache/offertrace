from dataclasses import replace
from datetime import datetime, timezone

import pytest

from offertrace.matching import Offer, evaluate
from offertrace.models import ProductDetails, gtin_key

UPC = "042406051293"


@pytest.fixture
def product():
    return ProductDetails(upc=UPC, brand="Shure", model_number="SM58-LC", variant="Black")


@pytest.fixture
def offer():
    return Offer(
        retailer="Sweetwater", product_url="https://www.sweetwater.com/store/detail/SM58--shure-sm58",
        title="Shure SM58 Black", observed_at=datetime.now(timezone.utc), verified=True,
        item_price_cents=8000, shipping_cents=0, pack_count=1, stock="in_stock", condition="new",
        gtins=frozenset({gtin_key("0042406051293")}), brand="Shure", model="SM58-LC",
        variants=("Black",),
    )


def test_exact_gtin_match(product, offer):
    result = evaluate(product, offer, 8500)
    assert result.match == "exact"
    assert result.total_before_tax_cents == 8000
    assert result.shipping_cents == 0
    assert "GTIN matches" in result.reasons[0]
    assert result.reference_comparison.relation == "below"
    assert result.reference_comparison.within_five_percent is False


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"variants": ("Silver",)}, "color conflicts"),
        ({"variants": (), "title": "Shure SM58 White"}, "color conflicts"),
        ({"model": "SM58S"}, "model number differs"),
        ({"brand": "Generic"}, "brand differs"),
        ({"gtins": frozenset({gtin_key("097855074126")})}, "GTIN differs"),
        ({"title": "Replacement parts for Shure SM58 Black"}, "accessory"),
        ({"title": "Shock mount for Shure SM58"}, "accessory"),
        ({"condition": "refurbished"}, "other than new"),
        ({"title": "Shure SM58 Renewed Black"}, "other than new"),
        ({"condition": "used"}, "other than new"),
        ({"condition": "open_box"}, "other than new"),
    ],
)
def test_conflicts_override_even_a_matching_gtin(product, offer, changes, reason):
    result = evaluate(product, replace(offer, **changes), 8000)
    assert result.match == "rejected"
    assert reason in result.reasons[0]
    assert result.reference_comparison is None


def test_variation_in_title_can_disqualify(product, offer):
    requested = product.model_copy(update={"variant": None, "title": "Shure SM58 128 GB"})
    result = evaluate(requested, replace(offer, title="Shure SM58 256 GB"), None)
    assert result.match == "rejected"
    assert "specification" in result.reasons[0]


@pytest.mark.parametrize(
    "changes",
    [
        {"variants": (), "title": "Shure SM58"},
        {"pack_count": None},
        {"condition": None},
        {"gtins": frozenset(), "brand": None, "model": None},
        {"gtins": frozenset({gtin_key("097855074126"), gtin_key(UPC)})},
    ],
)
def test_uncertain_candidates_never_become_exact(product, offer, changes):
    assert evaluate(product, replace(offer, **changes), None).match == "unverified"


def test_pack_comparison_preserves_rational_unit_price(product, offer):
    result = evaluate(product, replace(offer, pack_count=3, item_price_cents=23999), 8000)
    assert result.match == "pack_size"
    assert result.item_price_cents == 23999
    assert result.total_before_tax_cents == 23999
    assert result.pack_count == 3
    assert result.item_unit_price.model_dump() == {"price_cents": 23999, "units": 3}
    assert result.reference_comparison.relation == "below"
    assert result.reference_comparison.within_five_percent


def test_unknown_shipping_is_distinct_from_free_shipping(product, offer):
    result = evaluate(product, replace(offer, shipping_cents=None), None)
    assert result.match == "exact"
    assert result.shipping_cents is None
    assert result.total_before_tax_cents is None
    assert any("Shipping" in reason for reason in result.reasons)
