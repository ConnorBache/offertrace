import json
import re
from decimal import Decimal
from html import unescape
from urllib.parse import urlsplit

from .matching import Offer, ambiguous_pack, title_quantity, words
from .providers import (
    ProviderHTTP, SWEETWATER_PATH, cents, current_price, object_list, sweetwater_url,
    text_value, utc_now,
)
from .models import gtin_key

JSON_LD = re.compile(
    r"""<script\b[^>]*\btype\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script\s*>""",
    re.I | re.S,
)
BUNDLE_DATA = re.compile(r"""\s:bundle-callout-data=(["'])(.*?)\1""", re.S)
CONDITIONS = {
    "NewCondition": "new", "UsedCondition": "used", "RefurbishedCondition": "refurbished",
    "DamagedCondition": "damaged",
}
AVAILABILITY = {
    "InStock": "in_stock", "OutOfStock": "out_of_stock", "SoldOut": "out_of_stock",
    "Discontinued": "out_of_stock", "BackOrder": "backorder", "PreOrder": "preorder",
    "PreSale": "preorder", "InStoreOnly": "in_store_only",
}


def schema_name(value: object) -> str:
    return (text_value(value) or "").rsplit("/", 1)[-1]


def listing_key(url: str) -> str | None:
    canonical = sweetwater_url(url)
    if canonical:
        match = SWEETWATER_PATH.fullmatch(urlsplit(canonical).path)
        if match:
            return match[1].lower()
    return None


def _contiguous_zip(zip_code: str) -> bool:
    prefix = int(zip_code[:3])
    return (
        prefix == 5 or 10 <= prefix <= 89 or 100 <= prefix <= 339
        or 341 <= prefix <= 961 or 970 <= prefix <= 994
    )


def _shipping(offer: dict, zip_code: str) -> tuple[int | None, str | None]:
    # Sweetwater limits its advertised free shipping to the contiguous US.
    # Plain ZIP prefixes establish regional eligibility, not address deliverability.
    if not _contiguous_zip(zip_code):
        return None, None
    rates = set()
    for detail in object_list(offer.get("shippingDetails")):
        if set(detail) - {"@type", "shippingRate", "shippingDestination", "deliveryTime"}:
            return None, None
        destinations = object_list(detail.get("shippingDestination"))
        for region in destinations:
            if set(region) - {"@type", "addressCountry", "addressRegion", "postalCode"}:
                continue
            if region.get("addressCountry") != "US" or region.get("addressRegion") not in (None, "US", ["US"]):
                continue
            postal = region.get("postalCode")
            if postal is not None and postal != zip_code and not (
                isinstance(postal, list) and zip_code in postal
            ):
                continue
            rate = detail.get("shippingRate")
            if not isinstance(rate, dict) or rate.get("currency") != "USD":
                return None, None
            if set(rate) - {"@type", "value", "currency"}:
                return None, None
            rates.add(cents(rate.get("value")))
    if len(rates) == 1 and None not in rates:
        return rates.pop(), "Retailer publishes a shipping rate covering the supplied ZIP region."
    return None, None


def _products(html: str, url: str) -> list[dict]:
    products = []
    for script in JSON_LD.findall(html):
        try:
            data = json.loads(script, parse_float=Decimal)
        except (ValueError, RecursionError):
            continue
        for root in object_list(data):
            for node in [root, *object_list(root.get("@graph"))]:
                if schema_name(node.get("@type")) != "Product":
                    continue
                product_url = text_value(node.get("url")) or text_value(node.get("@id"))
                if product_url and listing_key(product_url) == listing_key(url) and node not in products:
                    products.append(node)
    return products


def _offer_row(product: dict, url: str) -> dict | None:
    offers = []
    for row in object_list(product.get("offers")):
        if schema_name(row.get("@type")) != "Offer":
            continue
        seller = row.get("seller")
        if seller is not None:
            seller_name = text_value(seller.get("name")) if isinstance(seller, dict) else text_value(seller)
            if words(seller_name) not in {"sweetwater", "sweetwater sound", "sweetwater sound llc"}:
                continue
        offer_url = text_value(row.get("url"))
        if offer_url and listing_key(offer_url) != listing_key(url):
            continue
        if row not in offers:
            offers.append(row)
    new = [row for row in offers if schema_name(row.get("itemCondition")) == "NewCondition"]
    if len(new) == 1:
        return new[0]
    if len(offers) == 1:
        return offers[0]
    return None


def _quantity(product: dict, title: str) -> int | None:
    declared = product.get("numberOfItems")
    mentioned = title_quantity(title)
    if declared is not None:
        if type(declared) is int and 1 <= declared <= 1000:
            return None if mentioned is not None and declared != mentioned else declared
        return None
    if ambiguous_pack(title):
        return mentioned
    # A regular Sweetwater product page describes one sellable unit unless it
    # advertises a pack, pair, or bundle. Quantities of component pieces are ignored.
    return 1


def _single_component(html: str, quantity: int | None) -> str | None:
    if quantity is None or quantity < 2:
        return None
    matches = BUNDLE_DATA.findall(html)
    if len(matches) != 1:
        return None
    try:
        data = json.loads(unescape(matches[0][1]))
    except (ValueError, RecursionError):
        return None
    entries = data.get("bundledItems") if isinstance(data, dict) else None
    if not (isinstance(entries, list) and len(entries) == 1 and isinstance(entries[0], dict)):
        return None
    item = entries[0]
    sku = text_value(item.get("itemId"))
    if sku and type(item.get("qty")) is int and item["qty"] == quantity:
        return sku.lower()
    return None


def parse_page(html: str, url: str, zip_code: str) -> Offer | None:
    products = _products(html, url)
    if len(products) != 1:
        return None
    product = products[0]
    row = _offer_row(product, url)
    title = text_value(product.get("name"))
    if not title or row is None:
        return None
    title = unescape(title)
    identifiers = set()
    for name in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14"):
        if value := text_value(product.get(name)):
            try:
                identifiers.add(gtin_key(value))
            except ValueError:
                continue
    brand = product.get("brand")
    variants = tuple(value for name in ("color", "size", "material", "pattern")
                     if (value := text_value(product.get(name))))
    price = current_price(row)
    if "eligibleCustomerType" in row or "eligibleQuantity" in row:
        price = None
    shipping, reason = _shipping(row, zip_code)
    quantity = _quantity(product, title)
    return Offer(
        retailer="Sweetwater", product_url=sweetwater_url(url), title=title,
        observed_at=utc_now(), verified=True, item_price_cents=price, shipping_cents=shipping,
        stock=AVAILABILITY.get(schema_name(row.get("availability"))),
        condition=CONDITIONS.get(schema_name(row.get("itemCondition"))),
        pack_count=quantity, gtins=frozenset(identifiers),
        brand=text_value(brand.get("name")) if isinstance(brand, dict) else text_value(brand),
        model=text_value(product.get("mpn")), variants=variants,
        category=text_value(product.get("category")), shipping_reason=reason,
        component_key=_single_component(html, quantity),
        accessory=bool(product.get("isAccessoryOrSparePartFor")),
    )


async def verify(http: ProviderHTTP, url: str, zip_code: str) -> Offer | None:
    canonical = sweetwater_url(url)
    if canonical is None:
        return None
    html = await http.read("Sweetwater", "GET", canonical, headers={"accept": "text/html"})
    return parse_page(html.decode("utf-8", errors="replace"), canonical, zip_code)
