import asyncio
from dataclasses import dataclass, replace

from .matching import Offer, evaluate, in_title, requested_quantity, title_conflict, words
from .models import CompareRequest, CompareResponse, OfferResult, ProductDetails
from .providers import AmazonAuth, ProviderError, ProviderHTTP, ShoppingResults, lookup_asin
from .sweetwater import listing_key, verify

MAX_RETAILER_CALLS = 6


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
        key = listing_key(offer.product_url)
        return ("sweetwater", key) if key else ("url", offer.product_url)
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
        result.match == "exact" and result.source == "retailer_page"
        and result.stock == "in_stock" and result.total_before_tax_cents is not None
        and result.product_url is not None
    )


def price_order(result: OfferResult) -> tuple:
    return (
        not delivered(result), result.total_before_tax_cents is None, result.total_before_tax_cents or 0,
        result.item_price_cents is None, result.item_price_cents or 0,
        result.retailer.casefold(), result.product_url or "",
    )


def with_verified_component(
    offer: Offer, checked: dict[tuple[str, ...], Offer], product: ProductDetails,
) -> Offer:
    if not offer.component_key or offer.pack_count == requested_quantity(product):
        return offer
    unit = checked.get(("sweetwater", offer.component_key))
    if (unit is None or unit.pack_count != 1 or unit.condition != "new" or title_conflict(unit)
            or not offer.brand or words(offer.brand) != words(unit.brand)):
        return offer
    return replace(
        offer, model=offer.model or unit.model, gtins=offer.gtins or unit.gtins,
        variants=offer.variants or unit.variants, component_confirmed=True,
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
    if not discovery_configured:
        raise ProviderError("Live discovery requires SERPAPI_API_KEY on the server.", 503)
    product = request.product
    if product is None:
        assert request.asin is not None and amazon is not None
        product = await lookup_asin(http, amazon, request.asin)

    shopping = ShoppingResults(http)
    candidates: dict[tuple[str, ...], Offer] = {}
    results: dict[tuple[str, ...], OfferResult] = {}
    checked: dict[tuple[str, ...], Offer] = {}
    check_notices: dict[tuple[str, ...], str] = {}
    attempted: set[tuple[str, ...]] = set()
    warnings: list[str] = []
    searches_succeeded = 0
    last_error = None

    async def check(key: tuple[str, ...]) -> tuple[tuple[str, ...], Offer, str | None]:
        candidate = candidates[key]
        assert candidate.product_url is not None
        try:
            confirmed = await verify(http, candidate.product_url, request.zip_code)
        except ProviderError as err:
            return key, candidate, str(err)
        if confirmed is None:
            return key, candidate, "Sweetwater did not publish an unambiguous product and offer for a candidate."
        return key, confirmed, None

    for query in queries(product):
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

        pending = [key for key in candidates if key[0] == "sweetwater" and key not in attempted]
        pending.sort(key=lambda key: candidate_rank(candidates[key], product))
        # Keep capacity for stronger candidates discovered in the next query.
        capacity = MAX_RETAILER_CALLS - len(attempted)
        limit = capacity if query.fallback else min(3, capacity)
        batch = pending[:limit]
        attempted.update(batch)
        for key, offer, notice in await asyncio.gather(*(check(key) for key in batch)):
            checked[key] = offer
            if notice:
                warnings.append(notice)
                check_notices[key] = notice
        for key, offer in checked.items():
            result = evaluate(product, with_verified_component(offer, checked, product),
                              request.amazon_reference_price_cents)
            if key in check_notices:
                result.reasons.append(check_notices[key])
            results[key] = result

    if not searches_succeeded and last_error is not None:
        raise last_error
    if any(key[0] == "sweetwater" and key not in attempted for key in candidates):
        warnings.append("Some Sweetwater candidates remained unchecked within the per-request verification limit.")

    named_links = {(words(offer.retailer), words(offer.title)) for offer in candidates.values() if offer.product_url}
    for key, offer in candidates.items():
        if key not in results and (offer.product_url or (words(offer.retailer), words(offer.title)) not in named_links):
            results[key] = evaluate(product, offer, request.amazon_reference_price_cents)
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
