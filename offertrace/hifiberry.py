import re
from dataclasses import dataclass, replace
from html import unescape
from urllib.parse import urlsplit

from .matching import NON_NEW, Offer, ambiguous_pack, in_title, title_quantity, words
from .models import Condition, ProductDetails, gtin_key
from .providers import (
    HIFIBERRY_HOST, HIFIBERRY_NAME, ProviderError, ProviderHTTP, hifiberry_url, object_list,
    text_value, utc_now,
)

STORE_API = f"https://{HIFIBERRY_HOST}/wp-json/wc/store/v1"
PRODUCT_LIMIT = 6
CART_HEADERS = {"Cookie": "", "Cache-Control": "no-store"}
DELIVERY_METHODS = {"hifiberry_standard_shipping"}


@dataclass(frozen=True)
class Listing:
    product_id: int
    offer: Offer
    can_quote: bool


def listing_key(url: str) -> str | None:
    canonical = hifiberry_url(url)
    return urlsplit(canonical).path.strip("/").rsplit("/", 1)[-1] if canonical else None


def supports_catalog(product: ProductDetails) -> bool:
    if product.brand:
        return words(product.brand) == "hifiberry"
    return in_title(HIFIBERRY_NAME, product.title)


def _usd_amount(data: object, field: str) -> int | None:
    if not isinstance(data, dict) or data.get("currency_code") != "USD" or data.get("currency_minor_unit") != 2:
        return None
    value = data.get(field)
    return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value) else None


def _attributes(product: dict) -> dict[str, str]:
    result = {}
    for attr in object_list(product.get("attributes")):
        values = [value for row in object_list(attr.get("terms")) if (value := text_value(row.get("name")))]
        if len(values) == 1:
            result[words(text_value(attr.get("name")))] = values[0]
    return result


def _condition(own_brand: bool, declared: str, labels: set[str]) -> Condition | None:
    if any("damaged" in label for label in labels | {declared}):
        return "damaged"
    for label in sorted(labels | {declared}):
        if match := NON_NEW.search(label):
            term = words(match.group())
            if term == "open box":
                return "open_box"
            if term in {"refurbished", "renewed", "reconditioned", "remanufactured"}:
                return "refurbished"
            return "used"
    return "new" if own_brand and declared in {"", "new", "brand new"} else None


def parse_listing(product: dict) -> Listing | None:
    title = text_value(product.get("name"))
    url = hifiberry_url(product.get("permalink"))
    product_id = product.get("id")
    if not title or not url or type(product_id) is not int or product_id <= 0:
        return None
    title = unescape(title)
    if (product.get("type") != "simple" or product.get("has_options") is not False
            or product.get("slug") != listing_key(url)):
        return None

    attrs = _attributes(product)
    categories = {words(text_value(row.get("name"))) for row in object_list(product.get("categories"))}
    tags = {words(text_value(row.get("name"))) for row in object_list(product.get("tags"))}
    brands = {words(text_value(row.get("name"))) for row in object_list(product.get("brands"))}
    own_brand = brands == {"hifiberry"} or (not brands and in_title(HIFIBERRY_NAME, title))
    condition = _condition(own_brand, words(attrs.get("condition")), categories | tags)
    stock = None
    if product.get("is_on_backorder") is True:
        stock = "backorder"
    elif product.get("is_in_stock") is False:
        stock = "out_of_stock"
    elif product.get("is_in_stock") is True and product.get("is_on_backorder") is False:
        stock = "in_stock"

    gtins = set()
    if gtin := text_value(product.get("global_unique_id")):
        try:
            gtins.add(gtin_key(gtin))
        except ValueError:
            pass
    model = attrs.get("mpn") or attrs.get("model number") or text_value(product.get("sku"))
    accessory = bool(categories & {"cases", "accessories", "replacement parts"})
    offer = Offer(
        retailer=HIFIBERRY_NAME, product_url=url, title=title, observed_at=utc_now(),
        verified=True, item_price_cents=_usd_amount(product.get("prices"), "price"), stock=stock,
        condition=condition, pack_count=title_quantity(title) if ambiguous_pack(title) else 1,
        brand=HIFIBERRY_NAME if own_brand else None, model=model if own_brand else None,
        gtins=frozenset(gtins), variants=tuple(attrs[k] for k in ("color", "size", "variant") if k in attrs),
        accessory=accessory,
    )
    quantity = product.get("add_to_cart")
    can_quote = (
        own_brand and product.get("is_purchasable") is True and stock == "in_stock"
        and isinstance(quantity, dict) and quantity.get("minimum") == 1 and quantity.get("multiple_of") == 1
    )
    return Listing(product_id, offer, can_quote)


async def find(http: ProviderHTTP, product: ProductDetails) -> list[Listing]:
    params: dict[str, str | int] = {"per_page": PRODUCT_LIMIT}
    if product.model_number and re.fullmatch(r"[A-Za-z0-9_-]+(?: [A-Za-z0-9_-]+)*", product.model_number):
        params["sku"] = product.model_number.replace(" ", "-")
    else:
        params["search"] = product.title or product.identifier or product.model_number or HIFIBERRY_NAME
    data, _ = await http.request_json(HIFIBERRY_NAME, "GET", f"{STORE_API}/products", params=params)
    if not isinstance(data, list):
        raise ProviderError("HiFiBerry returned an unexpected catalog response.")
    return [listing for row in object_list(data)[:PRODUCT_LIMIT] if (listing := parse_listing(row))]


async def verify(http: ProviderHTTP, url: str) -> Listing | None:
    if not (canonical := hifiberry_url(url)) or not (key := listing_key(canonical)):
        return None
    data = await http.json(HIFIBERRY_NAME, "GET", f"{STORE_API}/products/{key}")
    listing = parse_listing(data)
    return listing if listing and listing.offer.product_url == canonical else None


def _cart_item(cart: dict, listing: Listing) -> dict | None:
    items = cart.get("items")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return None
    item = items[0]
    if item.get("id") == listing.product_id and item.get("quantity") == 1:
        return item
    return None


def _rate(cart: dict, zip_code: str) -> int | None:
    packages = cart.get("shipping_rates")
    if (cart.get("has_calculated_shipping") is not True or cart.get("needs_shipping") is not True
            or not isinstance(packages, list) or len(packages) != 1 or not isinstance(packages[0], dict)):
        return None
    package = packages[0]
    destination = package.get("destination")
    if not isinstance(destination, dict) or destination.get("country") != "US" or destination.get("postcode") != zip_code:
        return None
    rates = [
        price for row in object_list(package.get("shipping_rates"))
        if row.get("method_id") in DELIVERY_METHODS and (price := _usd_amount(row, "price")) is not None
    ]
    return min(rates) if rates else None


async def quote(http: ProviderHTTP, listing: Listing, zip_code: str) -> Offer:
    cart, headers = await http.request_json(HIFIBERRY_NAME, "GET", f"{STORE_API}/cart", headers=CART_HEADERS)
    token = headers.get("Cart-Token")
    if not token or not isinstance(cart, dict) or cart.get("items") != []:
        raise ProviderError("HiFiBerry did not return an empty guest cart.")
    add, headers = await http.request_json(
        HIFIBERRY_NAME, "POST", f"{STORE_API}/cart/add-item",
        json={"id": listing.product_id, "quantity": 1}, headers={**CART_HEADERS, "Cart-Token": token},
    )
    if not isinstance(add, dict) or _cart_item(add, listing) is None:
        raise ProviderError("HiFiBerry did not confirm the requested cart item.")
    cart = await http.json(
        HIFIBERRY_NAME, "POST", f"{STORE_API}/cart/update-customer",
        json={"shipping_address": {"country": "US", "postcode": zip_code}},
        headers={**CART_HEADERS, "Cart-Token": headers.get("Cart-Token", token)},
    )
    item = _cart_item(cart, listing)
    if item is None:
        raise ProviderError("HiFiBerry's quote did not contain the requested cart item.")
    price = _usd_amount(item.get("totals"), "line_total")
    shipping = _rate(cart, zip_code)
    return replace(
        listing.offer, item_price_cents=price, shipping_cents=shipping, observed_at=utc_now(),
        shipping_reason="HiFiBerry quoted delivery for one purchasable pack to the supplied ZIP."
        if shipping is not None else None,
    )
