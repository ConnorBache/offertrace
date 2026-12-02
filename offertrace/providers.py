import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import ValidationError

from .matching import Offer, words
from .models import ProductDetails, gtin_key

USER_AGENT = "OfferTrace/0.1 (US retail offer comparison)"
SERPAPI_URL = "https://serpapi.com/search.json"
MARKETPLACE = "ATVPDKIKX0DER"
MAX_PROVIDER_CALLS = 22
REQUEST_DEADLINE_SECONDS = 25
CALL_TIMEOUT_SECONDS = 6
MAX_RESPONSE_BYTES = 4_000_000
SHOPPING_LIMIT = 10
STORE_LOOKUPS_PER_QUERY = 2
HIFIBERRY_HOST = "www.hifiberry.com"
HIFIBERRY_NAME = "HiFiBerry"
HIFIBERRY_PATH = re.compile(r"/shop/[a-z0-9-]+/([a-z0-9]+(?:-[a-z0-9]+)*)/?")
TRACKING_PARAMETERS = frozenset({
    "srsltid", "gclid", "gbraid", "wbraid", "msclkid", "fbclid", "cgaa", "irclickid",
})


class _PrivateResponseHeaders(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage().lower()
        if message.startswith("receive_response_headers.complete") and any(
            header in message for header in ("cart-token", "set-cookie")
        ):
            record.msg = "receive_response_headers.complete"
            record.args = ()
        return True


for _httpcore_logger in ("httpcore.http11", "httpcore.http2"):
    logging.getLogger(_httpcore_logger).addFilter(_PrivateResponseHeaders())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def object_list(value: Any) -> list[dict]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    return []


def text_value(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def cents(value: Any) -> int | None:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        return None
    try:
        amount = Decimal(value)
        if amount.is_finite() and 0 <= amount <= 1_000_000:
            minor = amount * 100
            if minor == minor.to_integral_value():
                return int(minor)
    except InvalidOperation:
        pass
    return None


def direct_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or len(raw) > 4096 or re.search(r"[\x00-\x20\\]", raw):
        return None
    try:
        url = urlsplit(raw)
        host = url.hostname or ""
        if (url.scheme != "https" or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host)
                or url.port not in (None, 443) or url.username or url.password
                or re.search(r"(^|\.)(?:google\.[a-z.]+|serpapi\.com|amazon\.[a-z.]+|amzn\.(?:to|com))$", host)
                or url.path in ("", "/")):
            return None
    except ValueError:
        return None
    params = [(key, val) for key, val in parse_qsl(url.query, keep_blank_values=True)
              if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMETERS]
    return urlunsplit(("https", host, url.path, urlencode(sorted(params)), ""))


def hifiberry_url(raw: Any) -> str | None:
    url = direct_url(raw)
    if url is None:
        return None
    parts = urlsplit(url)
    if (parts.hostname in (HIFIBERRY_HOST, "hifiberry.com") and not parts.query
            and HIFIBERRY_PATH.fullmatch(parts.path)):
        return f"https://{HIFIBERRY_HOST}{parts.path.rstrip('/')}/"
    return None


class ProviderError(Exception):
    """A sanitized error suitable for the API response."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class SerpApiTransport(httpx.AsyncBaseTransport):
    """Attach the query credential after HTTPX prepares its request log URL."""

    def __init__(self, key: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self.key = key
        self.transport = transport if transport is not None else httpx.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        public_url = request.url
        if self.key and str(public_url.copy_with(query=None)) == SERPAPI_URL:
            request.url = public_url.copy_merge_params({"api_key": self.key})
        try:
            return await self.transport.handle_async_request(request)
        finally:
            request.url = public_url

    async def aclose(self) -> None:
        await self.transport.aclose()


@dataclass
class ProviderHTTP:
    client: httpx.AsyncClient
    calls: int = 0
    deadline: float = field(default_factory=lambda: monotonic() + REQUEST_DEADLINE_SECONDS)

    async def request_json(
        self, provider: str, method: str, url: str, **kwargs: Any,
    ) -> tuple[Any, httpx.Headers]:
        remaining = self.deadline - monotonic()
        if self.calls >= MAX_PROVIDER_CALLS or remaining <= 0:
            raise ProviderError("The per-request provider limit was reached.", 504)
        self.calls += 1
        try:
            async with asyncio.timeout(min(remaining, CALL_TIMEOUT_SECONDS)):
                async with self.client.stream(method, url, **kwargs) as response:
                    if response.status_code == 404 and provider == "Amazon Catalog":
                        raise ProviderError("The ASIN was not found in the US Amazon catalog.", 404)
                    if not response.is_success:
                        raise ProviderError(f"{provider} returned HTTP {response.status_code}.")
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise ProviderError(f"{provider} response exceeded the size limit.")
                    try:
                        return json.loads(body, parse_float=Decimal), response.headers
                    except (ValueError, RecursionError):
                        raise ProviderError(f"{provider} returned invalid JSON.") from None
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderError(f"{provider} timed out.", 504) from None
        except (httpx.HTTPError, ValueError):
            raise ProviderError(f"{provider} connection failed.") from None

    async def json(self, provider: str, method: str, url: str, **kwargs: Any) -> dict:
        data, _ = await self.request_json(provider, method, url, **kwargs)
        if not isinstance(data, dict):
            raise ProviderError(f"{provider} returned an error or an unexpected response.")
        metadata = data.get("search_metadata")
        if provider.startswith("SerpApi") and isinstance(metadata, dict):
            if metadata.get("status") == "Success" and data.get("error") == (
                "Google hasn't returned any results for this query."
            ):
                return data
            if metadata.get("status") in ("Error", "Processing"):
                raise ProviderError(f"{provider} did not complete the search.")
        if data.get("error"):
            raise ProviderError(f"{provider} returned an error or an unexpected response.")
        return data


def _amazon_source(name: str) -> bool:
    return bool(re.match(r"^(amazon\b|amzn\b)", name, re.I))


def _shopping_offer(row: dict, merchant: Any, observed: datetime) -> Offer | None:
    retailer = text_value(merchant)
    if not retailer or _amazon_source(retailer):
        return None
    raw_link = row.get("direct_link") or row.get("link") or row.get("product_link")
    if isinstance(raw_link, str):
        try:
            host = urlsplit(raw_link).hostname or ""
        except ValueError:
            host = ""
        if re.search(r"(^|\.)(amazon\.[a-z.]+|amzn\.(to|com))$", host):
            return None
    url = direct_url(raw_link)
    supported_url = hifiberry_url(url)
    if supported_url or words(retailer).startswith("hifiberry"):
        retailer = HIFIBERRY_NAME
    price_text = text_value(row.get("price"))
    price = None
    if price_text and re.fullmatch(r"(?:US\s*)?\$[0-9,]+(?:\.[0-9]{2})?", price_text):
        price = cents(row.get("extracted_price"))
        if price is None:
            price = cents(price_text.split("$")[-1].replace(",", ""))
    title = text_value(row.get("title"))
    if not title and not url:
        return None
    return Offer(retailer, supported_url or url, title, observed, item_price_cents=price,
                 discovery_id=text_value(row.get("product_id")))


@dataclass
class ShoppingResults:
    http: ProviderHTTP
    seen_tokens: set[str] = field(default_factory=set)

    async def discover(self, query: str) -> tuple[list[Offer], list[str]]:
        params = {"engine": "google_shopping", "q": query, "gl": "us", "hl": "en",
                  "google_domain": "google.com", "location": "United States", "no_cache": "true"}
        payload = await self.http.json("SerpApi Shopping", "GET", SERPAPI_URL, params=params)
        rows = payload.get("shopping_results", [])
        if not isinstance(rows, list):
            raise ProviderError("SerpApi Shopping returned an unexpected result list.")
        rows = object_list(rows)[:SHOPPING_LIMIT]
        observed = utc_now()
        offers = []
        warnings = []
        for row in rows:
            offer = _shopping_offer(row, row.get("source"), observed)
            if offer:
                offers.append(offer)

        # Google's shopping cards often link to Google itself. Expand the most relevant
        # cards to get first-party merchant links from the documented Stores result.
        ranked = sorted(rows, key=lambda row: not words(text_value(row.get("source"))).startswith("hifiberry"))
        lookups = 0
        for row in ranked:
            token = text_value(row.get("immersive_product_page_token"))
            if not token or len(token) > 2500 or token in self.seen_tokens:
                continue
            self.seen_tokens.add(token)
            lookups += 1
            try:
                store_offers = await self.stores(token)
                card = _shopping_offer(row, row.get("source"), observed)
                if card and not card.product_url and any(
                    store.retailer == card.retailer and store.product_url for store in store_offers
                ):
                    offers.remove(card)
                offers.extend(store_offers)
            except ProviderError as error:
                warnings.append(str(error))
            if lookups >= STORE_LOOKUPS_PER_QUERY:
                break
        return offers, warnings

    async def stores(self, token: str) -> list[Offer]:
        params = {"engine": "google_immersive_product", "page_token": token,
                  "more_stores": "true", "no_cache": "true"}
        payload = await self.http.json("SerpApi Stores", "GET", SERPAPI_URL, params=params)
        results = payload.get("product_results")
        if not isinstance(results, dict):
            return []
        observed = utc_now()
        return [offer for row in object_list(results.get("stores"))[:13]
                if (offer := _shopping_offer(row, row.get("name"), observed))]


@dataclass(frozen=True)
class AmazonAuth:
    client_id: str
    client_secret: str
    refresh_token: str


async def lookup_asin(http: ProviderHTTP, auth: AmazonAuth, asin: str) -> ProductDetails:
    token = await http.json("Amazon authorization", "POST", "https://api.amazon.com/auth/o2/token",
                            data={"grant_type": "refresh_token", "client_id": auth.client_id,
                                  "client_secret": auth.client_secret, "refresh_token": auth.refresh_token})
    access = text_value(token.get("access_token"))
    if not access:
        raise ProviderError("Amazon authorization did not return an access token.")
    payload = await http.json(
        "Amazon Catalog", "GET", f"https://sellingpartnerapi-na.amazon.com/catalog/2022-04-01/items/{asin}",
        headers={"x-amz-access-token": access, "x-amz-date": utc_now().strftime("%Y%m%dT%H%M%SZ")},
        params={"marketplaceIds": MARKETPLACE, "includedData": "identifiers,summaries,attributes",
                "locale": "en_US"},
    )
    return catalog_product(payload)


def catalog_product(payload: dict) -> ProductDetails:
    summary = next((row for row in object_list(payload.get("summaries"))
                    if row.get("marketplaceId") == MARKETPLACE), {})
    ids = set()
    for row in object_list(payload.get("identifiers")):
        if row.get("marketplaceId") != MARKETPLACE:
            continue
        for entry in object_list(row.get("identifiers")):
            value = text_value(entry.get("identifier"))
            if value and entry.get("identifierType") in {"UPC", "EAN", "GTIN"}:
                try:
                    ids.add(gtin_key(value))
                except ValueError:
                    continue

    attributes = payload.get("attributes")
    attributes = attributes if isinstance(attributes, dict) else {}

    def attribute(name: str) -> str | int | None:
        for row in object_list(attributes.get(name)):
            if row.get("marketplace_id") in (None, MARKETPLACE):
                value = row.get("value")
                if isinstance(value, (str, int)) and not isinstance(value, bool):
                    return value
        return None

    size_or_color = list(dict.fromkeys(
        val for field in ("color", "size", "style") if (val := text_value(summary.get(field)))
    ))
    if not size_or_color:
        size_or_color = list(dict.fromkeys(
            val for field in ("color", "size", "style") if (val := text_value(attribute(field)))
        ))
    pack = attribute("item_package_quantity")
    if not isinstance(pack, int):
        pack = attribute("number_of_items")
    try:
        return ProductDetails(
            gtin=next(iter(ids)) if len(ids) == 1 else None,
            brand=text_value(summary.get("brand")) or text_value(attribute("brand")),
            model_number=text_value(summary.get("modelNumber")) or text_value(attribute("model_number")),
            title=text_value(summary.get("itemName")) or text_value(attribute("item_name")),
            variant=" ".join(size_or_color) or None, pack_count=pack if isinstance(pack, int) else None,
        )
    except ValidationError:
        raise ProviderError("The US catalog item lacks usable details. Supply product details directly.", 422) from None
