import asyncio
from dataclasses import dataclass

from . import hifiberry
from .matching import Offer, evaluate, in_title, title_conflict, words
from .models import CompareRequest, CompareResponse, OfferResult, ProductDetails
from .providers import AmazonAuth, ProviderError, ProviderHTTP, ShoppingResults, hifiberry_url, lookup_asin

MAX_LISTING_LOOKUPS = 4
MAX_SHIPPING_QUOTES = 2


@dataclass(frozen=True)
class Query:
    value: str
    fallback: bool = False


def queries(product: ProductDetails) -> list[Query]:
    result = []
    if product.identifier:
        result.append(Query(product.identifier))
    if product.brand and product.model_number:
        result.append(Query(f"{product.brand} {product.model_number}"))
    if product.title:
        # Caller-supplied color, size, etc. is kept when the title lacks it.
        title = product.title
        if product.variant and not in_title(product.variant, title):
            title += f" {product.variant}"
        if product.pack_count and product.pack_count > 1:
            title += f" {product.pack_count}-pack"
        if not any(words(query.value) == words(title) for query in result):
            result.append(Query(title, fallback=True))
    return result


def candidate_key(offer: Offer) -> tuple[str, ...]:
    if offer.product_url:
        return ("url", offer.product_url)
    if offer.discovery_id:
        return ("card", words(offer.retailer), offer.discovery_id)
    return ("title", words(offer.retailer), words(offer.title))


def candidate_rank(offer: Offer, product: ProductDetails) -> tuple:
    return (
        bool(title_conflict(offer)),
        not (product.identifier and in_title(product.identifier, offer.title)),
        not (product.model_number and in_title(product.model_number, offer.title)),
        not (product.brand and in_title(product.brand, offer.title)),
        offer.item_price_cents is None, offer.item_price_cents or 0,
    )


def delivered(result: OfferResult) -> bool:
    return (
        result.match == "exact" and result.source == "retailer_api"
        and result.stock == "in_stock" and result.total_before_tax_cents is not None
        and result.product_url is not None
    )


def price_order(result: OfferResult) -> tuple:
    return (
        not delivered(result), result.total_before_tax_cents is None, result.total_before_tax_cents or 0,
        result.item_price_cents is None, result.item_price_cents or 0,
        result.retailer.casefold(), result.product_url or "",
    )


async def compare(
    request: CompareRequest, http: ProviderHTTP, amazon: AmazonAuth | None,
    *, discovery_configured: bool, fixture: bool = False,
) -> CompareResponse:
    if request.asin and amazon is None:
        raise ProviderError(
            "ASIN lookup is not configured. Supply product.upc, product.gtin, "
            "or product.brand and product.model_number. A title can be used for discovery.", 503,
        )
    product = request.product
    if product is None:
        assert request.asin is not None and amazon is not None
        product = await lookup_asin(http, amazon, request.asin)
    catalog_supported = hifiberry.supports_catalog(product)
    if not discovery_configured and not catalog_supported:
        raise ProviderError(
            "Live shopping discovery requires SERPAPI_API_KEY on the server. "
            "HiFiBerry products can be searched directly by brand and model without a key.", 503,
        )

    shopping = ShoppingResults(http)
    candidates: dict[tuple[str, ...], Offer] = {}
    results: dict[tuple[str, ...], OfferResult] = {}
    packs: dict[tuple[str, ...], hifiberry.Listing] = {}
    attempted: set[tuple[str, ...]] = set()
    warnings: list[str] = []
    searches_succeeded = 0
    last_error = None
    quotes = 0

    def evaluate_offer(offer: Offer) -> OfferResult:
        return evaluate(product, offer, request.amazon_reference_price_cents)

    async def quote(listing: hifiberry.Listing, result: OfferResult) -> OfferResult:
        nonlocal quotes
        if not listing.can_quote:
            return result
        if quotes >= MAX_SHIPPING_QUOTES:
            result.reasons.append("The per-request shipping quote limit was reached.")
            return result
        quotes += 1
        try:
            return evaluate_offer(await hifiberry.quote(http, listing, request.zip_code))
        except ProviderError as err:
            warnings.append(str(err))
            result.reasons.append(str(err))
            return result

    async def record(listings: list[hifiberry.Listing]) -> None:
        priced = sorted(listings, key=lambda listing: (
            listing.offer.item_price_cents is None, listing.offer.item_price_cents or 0,
        ))
        for listing in priced:
            key = candidate_key(listing.offer)
            if key in results and results[key].source == "retailer_api":
                continue
            candidates[key] = listing.offer
            result = evaluate_offer(listing.offer)
            if result.match == "exact":
                result = await quote(listing, result)
            elif result.match == "pack_size":
                packs[key] = listing
            results[key] = result

    async def check(key: tuple[str, ...]) -> hifiberry.Listing | None:
        candidate = candidates[key]
        assert candidate.product_url is not None
        try:
            confirmed = await hifiberry.verify(http, candidate.product_url)
            if confirmed is not None:
                return confirmed
            notice = "HiFiBerry did not return an unambiguous catalog listing for the candidate."
        except ProviderError as err:
            notice = str(err)
        warnings.append(notice)
        result = evaluate_offer(candidate)
        result.reasons.append(notice)
        results[key] = result
        return None

    if catalog_supported:
        try:
            listings = await hifiberry.find(http, product)
            searches_succeeded += 1
            await record(listings)
        except ProviderError as err:
            last_error = err
            warnings.append(str(err))
    if not discovery_configured:
        warnings.append("Only the HiFiBerry catalog was searched. SerpApi discovery is unconfigured.")

    for query in queries(product) if discovery_configured else ():
        if query.fallback and any(delivered(result) for result in results.values()):
            continue
        try:
            found, notices = await shopping.discover(query.value)
            searches_succeeded += 1
            warnings.extend(notices)
        except ProviderError as err:
            last_error = err
            warnings.append(str(err))
            continue
        for offer in found:
            candidates.setdefault(candidate_key(offer), offer)

        pending = [
            key for key, offer in candidates.items()
            if offer.product_url and hifiberry_url(offer.product_url) and key not in attempted and key not in results
        ]
        pending.sort(key=lambda key: candidate_rank(candidates[key], product))
        # Keep capacity for stronger candidates discovered in the next query.
        capacity = MAX_LISTING_LOOKUPS - len(attempted)
        limit = capacity if query.fallback else min(2, capacity)
        batch = pending[:limit]
        attempted.update(batch)
        checked = await asyncio.gather(*(check(key) for key in batch))
        await record([listing for listing in checked if listing is not None])

    if not searches_succeeded and last_error is not None:
        raise last_error
    if any(offer.product_url and hifiberry_url(offer.product_url) and key not in results
           for key, offer in candidates.items()):
        warnings.append("Some HiFiBerry candidates remained unchecked within the per-request verification limit.")
    for key, listing in packs.items():
        results[key] = await quote(listing, results[key])

    named_links = {(words(offer.retailer), words(offer.title)) for offer in candidates.values() if offer.product_url}
    for key, offer in candidates.items():
        if key not in results and (offer.product_url or (words(offer.retailer), words(offer.title)) not in named_links):
            results[key] = evaluate_offer(offer)
    ordered = sorted(results.values(), key=price_order)
    best = next((result for result in ordered if delivered(result)), None)
    return CompareResponse(
        mode="fixture" if fixture else "live", zip_code=request.zip_code, product=product,
        best_verified_exact_offer=best,
        other_exact_matches=[result for result in ordered if result.match == "exact" and result is not best],
        pack_size_comparisons=[result for result in ordered if result.match == "pack_size"],
        unverified_candidates=[result for result in ordered if result.match == "unverified"],
        rejected_candidates=[result for result in ordered if result.match == "rejected"],
        warnings=list(dict.fromkeys(warnings)),
    )
