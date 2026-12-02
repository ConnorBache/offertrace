import re
from dataclasses import dataclass, replace
from datetime import datetime

from .models import (
    Condition, Match, OfferResult, ProductDetails, ReferenceComparison, Stock, UnitPrice,
    gtin_key,
)

PACK_COUNT = re.compile(
    r"\b(?:pack|set|case|box)\s+of\s+([0-9]+)\b|\b([0-9]+)[ -]?"
    r"(?:packs?\b|count\b|ct\b|pk\b)", re.I
)
PACK_CUE = re.compile(r"\b(?:multi[ -]?pack|bundle|assortment|value pack|twin pack|"
                      r"double pack|triple pack|pack of|set of|pairs?)\b", re.I)
ACCESSORY = re.compile(
    r"\b(?:accessor(?:y|ies)|replacement (?:parts?|pads?|cables?|batter(?:y|ies)|"
    r"caps?|filters?|remotes?|earcups?)|(?:case|cover|adapter|mount|stand|charger|"
    r"cable|holder|sleeve|screen protector) for|compatible with|fits models?)\b", re.I
)
NON_NEW = re.compile(r"\b(refurbished|renewed|reconditioned|remanufactured|"
                     r"open[ -]box|pre[ -]owned|second[ -]hand|used|scratch and dent|demo unit)\b",
                     re.I)
SPECS = re.compile(r"\b([0-9]+(?:\.[0-9]+)?)\s*(gb|tb|ml|mah|oz|watts?|w|volts?|v|inches|inch)\b")
COLORS = re.compile(r"\b(black|white|red|blue|green|silver|gr[ae]y|yellow|pink|purple|orange|"
                    r"brown|beige|gold|navy)\b")


def words(value: str | None) -> str:
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def model_key(value: str | None) -> str:
    return re.sub(r"[\s_\-‐‑–]+", "", (value or "").casefold())


def in_title(phrase: str, title: str | None) -> bool:
    return f" {words(phrase)} " in f" {words(title)} "


def title_quantity(title: str | None) -> int | None:
    counts = {int(first or second) for first, second in PACK_COUNT.findall(title or "")
              if len(first or second) <= 4}
    if len(counts) == 1:
        count = counts.pop()
        return count if 1 <= count <= 1000 else None
    if not counts and re.search(r"\b(?:sold as a pair|matched pair|twin pack)\b", title or "", re.I):
        return 2
    return None


def ambiguous_pack(title: str | None) -> bool:
    return bool(PACK_COUNT.search(title or "") or PACK_CUE.search(title or ""))


def requested_quantity(product: ProductDetails) -> int | None:
    if product.pack_count is not None:
        return product.pack_count
    if ambiguous_pack(product.title):
        return title_quantity(product.title)
    return 1


@dataclass(frozen=True)
class Offer:
    retailer: str
    product_url: str | None
    title: str | None
    observed_at: datetime
    verified: bool = False
    item_price_cents: int | None = None
    shipping_cents: int | None = None
    stock: Stock | None = None
    condition: Condition | None = None
    pack_count: int | None = None
    gtins: frozenset[str] = frozenset()
    brand: str | None = None
    model: str | None = None
    variants: tuple[str, ...] = ()
    category: str | None = None
    shipping_reason: str | None = None
    discovery_id: str | None = None
    component_key: str | None = None
    component_confirmed: bool = False
    accessory: bool = False


def title_conflict(offer: Offer) -> str | None:
    if offer.accessory or ACCESSORY.search(offer.title or "") or (
        offer.category and re.search(r"\breplacement parts\b", offer.category, re.I)
    ):
        return "Listing describes an accessory or replacement part."
    if NON_NEW.search(offer.title or "") or (offer.condition and offer.condition != "new"):
        return "Listing indicates a condition other than new."
    return None


def classify(product: ProductDetails, offer: Offer) -> tuple[Match, list[str], bool]:
    conflict = title_conflict(offer)
    if conflict:
        return "rejected", [conflict], False

    if not offer.verified:
        probable = bool(
            product.identifier and in_title(product.identifier, offer.title)
            or product.brand and product.model_number
            and in_title(product.brand, offer.title) and in_title(product.model_number, offer.title)
            and (not product.variant or in_title(product.variant, offer.title))
        )
        return "unverified", ["Shopping result only. Retailer identity and offer terms are unverified."], probable

    identifier = gtin_key(product.identifier) if product.identifier else None
    gtin_match = identifier is not None and identifier in offer.gtins
    if len(offer.gtins) > 1:
        return "unverified", ["Retailer page publishes multiple distinct GTINs."], False
    if identifier and offer.gtins and not gtin_match:
        return "rejected", ["Retailer GTIN differs from the requested GTIN."], False
    if product.brand and offer.brand and words(product.brand) != words(offer.brand):
        return "rejected", ["Retailer brand differs from the requested brand."], False
    if product.model_number and offer.model and model_key(product.model_number) != model_key(offer.model):
        return "rejected", ["Retailer model number differs from the requested model."], False

    spec_reason = specification_conflict(product, offer)
    if spec_reason:
        return "rejected", [spec_reason], False

    same_model = bool(product.brand and product.model_number and offer.brand and offer.model)
    if not (gtin_match or same_model):
        return "unverified", ["Retailer page lacked a matching GTIN or brand and model number."], False
    reasons = ["Retailer GTIN matches the requested identifier." if gtin_match
               else "Retailer brand and manufacturer model number match."]
    if offer.component_confirmed:
        reasons.append("Retailer identifies the checked single-unit listing as the only product in this pack.")

    if product.variant:
        variants = " ".join(offer.variants)
        if not (in_title(product.variant, variants) or in_title(product.variant, offer.title)):
            return "unverified", reasons + ["Requested variant could not be confirmed."], False
        reasons.append("Retailer product data confirms the requested variant.")

    if offer.condition != "new":
        return "unverified", reasons + ["Retailer condition is unknown."], False

    requested = requested_quantity(product)
    if requested is None or offer.pack_count is None:
        return "unverified", reasons + ["Pack count could not be confirmed on both sides."], False
    if requested != offer.pack_count:
        reasons.append(f"Retailer sells {offer.pack_count} per pack. The request is for {requested}.")
        return "pack_size", reasons, True
    reasons.append(f"Retailer listing is new and the pack count is {requested}.")
    return "exact", reasons, True


def specification_conflict(product: ProductDetails, offer: Offer) -> str | None:
    requested = SPECS.findall(" ".join(filter(None, (product.title, product.variant))).casefold())
    actual = SPECS.findall(" ".join(filter(None, (offer.title, *offer.variants))).casefold())
    units = {"watts": "w", "watt": "w", "volts": "v", "volt": "v", "inches": "inch"}
    for size, unit in requested:
        normalized = units.get(unit, unit)
        sizes = {value for value, kind in actual if units.get(kind, kind) == normalized}
        if sizes and size not in sizes:
            return f"Retailer listing conflicts with the requested {size} {unit} specification."
    wanted_colors = set(COLORS.findall(words(product.variant))) or set(COLORS.findall(words(product.title)))
    actual_colors = set(COLORS.findall(words(" ".join(offer.variants)))) or set(COLORS.findall(words(offer.title)))
    wanted_colors = {"gray" if color == "grey" else color for color in wanted_colors}
    actual_colors = {"gray" if color == "grey" else color for color in actual_colors}
    if wanted_colors and actual_colors and wanted_colors.isdisjoint(actual_colors):
        return "Retailer color conflicts with the requested variant."
    if product.variant and offer.variants:
        known_variant = words(" ".join(offer.variants))
        # When both sides name a single attribute, a retailer declaration
        # takes precedence over contradictory title text.
        if (len(offer.variants) == 1 and not wanted_colors and not requested
                and not in_title(product.variant, known_variant)):
            return "Retailer variant differs from the requested variant."
    return None


def compare_reference(
    reference: int, requested_units: int, item_price: UnitPrice
) -> ReferenceComparison:
    offer_scaled = item_price.price_cents * requested_units
    reference_scaled = reference * item_price.units
    relation = "below" if offer_scaled < reference_scaled else (
        "above" if offer_scaled > reference_scaled else "equal"
    )
    within = abs(offer_scaled - reference_scaled) * 100 <= reference_scaled * 5
    verdict = (f"The offer's item price per unit is {relation} the reference."
               if relation != "equal" else "The item prices per unit are equal.")
    offer_units = "unit" if item_price.units == 1 else "units"
    reference_units = "unit" if requested_units == 1 else "units"
    explanation = (
        f"The offer is {item_price.price_cents} cents / {item_price.units} {offer_units}. "
        f"The reference is {reference} cents / {requested_units} {reference_units}. "
        f"{verdict} Shipping is excluded. The reference does not identify a seller."
    )
    return ReferenceComparison(
        amazon_item_unit_price=UnitPrice(price_cents=reference, units=requested_units),
        offer_item_unit_price=item_price,
        relation=relation,
        within_five_percent=within,
        explanation=explanation,
    )


def evaluate(product: ProductDetails, offer: Offer, reference: int | None) -> OfferResult:
    if offer.pack_count is None and not offer.verified:
        offer = replace(offer, pack_count=title_quantity(offer.title))
    match, reasons, probable = classify(product, offer)
    if offer.verified:
        if offer.item_price_cents is None:
            reasons.append("Retailer item price in USD is unknown.")
        if offer.stock is None:
            reasons.append("Retailer stock is unknown.")
        if offer.shipping_reason:
            reasons.append(offer.shipping_reason)
        if offer.shipping_cents is None:
            reasons.append("Shipping to the supplied ZIP code is unknown.")
    item_price = None
    if offer.item_price_cents is not None and offer.pack_count is not None:
        item_price = UnitPrice(price_cents=offer.item_price_cents, units=offer.pack_count)
    requested = requested_quantity(product)
    comparison = None
    if probable and reference is not None and item_price is not None and requested is not None:
        comparison = compare_reference(reference, requested, item_price)
    total = None
    if offer.item_price_cents is not None and offer.shipping_cents is not None:
        total = offer.item_price_cents + offer.shipping_cents
    return OfferResult(
        retailer=offer.retailer, product_url=offer.product_url, title=offer.title, match=match,
        source="retailer_page" if offer.verified else "shopping_search",
        item_price_cents=offer.item_price_cents, shipping_cents=offer.shipping_cents,
        total_before_tax_cents=total, stock=offer.stock, condition=offer.condition,
        pack_count=offer.pack_count, item_unit_price=item_price, observed_at=offer.observed_at,
        reasons=reasons, reference_comparison=comparison,
    )
