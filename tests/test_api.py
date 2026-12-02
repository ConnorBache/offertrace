import asyncio
import json
import logging
from urllib.parse import parse_qs

import httpx
import pytest

from offertrace.api import Settings, create_app
from offertrace.demo import DEMO_REQUEST, app as demo_app, fixture_data, fixture_provider
from offertrace.providers import (
    HIFIBERRY_HOST, MAX_PROVIDER_CALLS, AmazonAuth, ProviderError, ProviderHTTP,
)

URL = "https://www.hifiberry.com/shop/boards/hifiberry-dac2-hd/"
GET_PRODUCT = "/wp-json/wc/store/v1/products/hifiberry-dac2-hd"
UPC = "4260439550699"
SHOPPING_ONLY = {"zip_code": "10001", "product": {"gtin": UPC}}


def post(handler=None, body=None, settings=None, fixture=True):
    app = demo_app if handler is None else create_app(
        settings or Settings(), transport=httpx.MockTransport(handler), fixture=fixture,
    )

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/v1/compare", json=DEMO_REQUEST if body is None else body)

    return asyncio.run(run())


def row(link, source="HiFiBerry"):
    return {"source": source, "title": "HiFiBerry DAC2 HD", "product_link": link,
            "price": "$9.95", "extracted_price": 9.95}


def test_fixture_endpoint():
    response = post()
    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "fixture"
    best = payload["best_verified_exact_offer"]
    assert best["product_url"] == URL
    assert best["item_price_cents"] == 10900
    assert best["shipping_cents"] == 3800
    assert best["total_before_tax_cents"] == 14700
    assert best["source"] == "retailer_api"
    assert best["stock"] == "in_stock"
    assert best["observed_at"].endswith("Z")
    assert not payload["other_exact_matches"]
    pack, = payload["pack_size_comparisons"]
    assert pack["item_price_cents"] == 19901
    assert pack["item_unit_price"] == {"price_cents": 19901, "units": 2}
    candidate, = payload["unverified_candidates"]
    assert candidate["item_price_cents"] == 9800
    assert candidate["source"] == "shopping_search"
    assert candidate["shipping_cents"] is None
    assert candidate["stock"] is None


def test_supported_catalog_works_without_serpapi_and_uses_a_guest_cart(caplog):
    seen = []
    caplog.set_level(logging.INFO, logger="httpx")

    def handler(request):
        seen.append(request)
        assert request.url.host == HIFIBERRY_HOST
        return fixture_provider(request)

    payload = post(handler, fixture=False).json()
    assert payload["mode"] == "live"
    assert payload["best_verified_exact_offer"]["total_before_tax_cents"] == 14700
    assert len(seen) == 4
    lookup, cart, add, quote = seen
    assert lookup.url.params["sku"] == "DAC2-HD"
    assert cart.method == "GET" and not cart.headers.get("cart-token")
    assert json.loads(add.content) == {"id": 1, "quantity": 1}
    assert add.headers["cart-token"] == "fixture-cart"
    assert quote.headers["cart-token"] == "fixture-cart-1"
    assert json.loads(quote.content) == {"shipping_address": {"country": "US", "postcode": "10001"}}
    assert all(not request.headers.get("cookie") for request in seen)
    assert "fixture-cart" not in caplog.text


def test_transport_debug_omits_cart_credentials(caplog):
    caplog.set_level(logging.DEBUG, logger="httpcore.http11")
    logging.getLogger("httpcore.http11").debug(
        "receive_response_headers.complete return_value=%r", [(b"Cart-Token", b"fixture-secret")]
    )
    assert "receive_response_headers.complete" in caplog.text
    assert "fixture-secret" not in caplog.text


def test_missing_shipping_preserves_exact_match_and_prevents_a_winner():
    response = post(fixture_provider, {**DEMO_REQUEST, "zip_code": "99501"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["best_verified_exact_offer"] is None
    exact, = payload["other_exact_matches"]
    assert exact["item_price_cents"] == 10900
    assert exact["shipping_cents"] is None
    assert exact["total_before_tax_cents"] is None


@pytest.mark.parametrize("change", ["zip", "currency", "item", "pickup", "nonempty-cart"])
def test_cart_must_quote_the_exact_item_in_usd_to_the_requested_zip(change):
    def handler(request):
        if change == "nonempty-cart" and request.url.path.endswith("/cart"):
            return httpx.Response(200, json={"items": [{"id": 1}]}, headers={"Cart-Token": "fixture-cart"})
        original = fixture_provider(request)
        if not request.url.path.endswith("/update-customer"):
            return original
        cart = original.json()
        if change == "item":
            cart["items"][0]["id"] += 100
        elif change == "zip":
            cart["shipping_rates"][0]["destination"]["postcode"] = "10002"
        elif change == "pickup":
            cart["shipping_rates"][0]["shipping_rates"] = cart["shipping_rates"][0]["shipping_rates"][-1:]
        elif change == "currency":
            for rate in cart["shipping_rates"][0]["shipping_rates"]:
                rate["currency_code"] = "CHF"
        return httpx.Response(200, json=cart)

    payload = post(handler, fixture=False).json()
    assert payload["best_verified_exact_offer"] is None
    exact, = payload["other_exact_matches"]
    assert exact["shipping_cents"] is None
    assert exact["total_before_tax_cents"] is None


def test_failed_cart_degrades_to_known_item_price():
    def handler(request):
        if request.url.path.endswith("/update-customer"):
            return httpx.Response(503)
        return fixture_provider(request)

    payload = post(handler, fixture=False).json()
    assert payload["best_verified_exact_offer"] is None
    exact, = payload["other_exact_matches"]
    assert exact["item_price_cents"] == 10900
    assert exact["total_before_tax_cents"] is None
    assert "HiFiBerry returned HTTP 503." in payload["warnings"]


def test_snippet_never_wins_and_amazon_and_google_wrappers_are_not_direct_links():
    rows = [
        row("https://www.google.com/search?q=Shure", source="Music Store"),
        row("https://www.amazon.com/dp/B000CZ0R42", source="Other Store"),
        row("https://shop.example/product/SM58", source="Amazon.com"),
    ]
    payload = post(lambda _: httpx.Response(200, json={"shopping_results": rows}), SHOPPING_ONLY).json()
    assert payload["best_verified_exact_offer"] is None
    candidate, = payload["unverified_candidates"]
    assert candidate["product_url"] is None
    assert candidate["total_before_tax_cents"] is None


def test_shopping_and_retailer_duplicates_are_checked_once():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == "serpapi.com":
            rows = [row(URL), row(URL + "?utm_source=test"), row(URL.replace("www.", "").rstrip("/"))]
            return httpx.Response(200, json={"shopping_results": rows})
        return fixture_provider(request)

    payload = post(handler, SHOPPING_ONLY).json()
    assert sum(request.url.path == GET_PRODUCT for request in seen) == 1
    assert payload["best_verified_exact_offer"]["product_url"] == URL
    assert not payload["other_exact_matches"]
    assert not payload["unverified_candidates"]
    assert seen[0].url.params["q"] == UPC


def test_only_allowed_products_are_fetched_and_redirects_stay_unverified():
    calls = []
    rows = [row(URL), row(URL + "?condition=used"), row("https://www.hifiberry.com.example/shop/boards/a"),
            row("https://www.hifiberry.com/shop/search")]

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": rows})
        assert request.url.path == GET_PRODUCT
        return httpx.Response(302, headers={"Location": "https://outside.example/product"})

    payload = post(handler, SHOPPING_ONLY).json()
    assert calls == ["serpapi.com", HIFIBERRY_HOST]
    assert payload["best_verified_exact_offer"] is None
    assert len(payload["unverified_candidates"]) == 4
    assert "HiFiBerry returned HTTP 302." in payload["warnings"]


def test_cheapest_known_delivered_offer_wins_over_cheaper_item():
    second = URL.replace("hifiberry-dac2-hd/", "second/")

    def handler(request):
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": [row(URL), row(second)]})
        if request.url.path.endswith("/products/second"):
            item = fixture_data("catalog.json")[0]
            item.update(id=2, slug="second", permalink=second)
            item["prices"]["price"] = "10000"
            return httpx.Response(200, json=item)
        response = fixture_provider(request)
        if request.url.path.endswith("/update-customer") and request.headers["cart-token"] == "fixture-cart-2":
            cart = response.json()
            cart["items"][0]["totals"]["line_total"] = "10000"
            rates = cart["shipping_rates"][0]["shipping_rates"]
            for rate in rates:
                rate["price"] = "5000"
            return httpx.Response(200, json=cart)
        return response

    payload = post(handler, SHOPPING_ONLY).json()
    assert payload["best_verified_exact_offer"]["product_url"] == URL
    other, = payload["other_exact_matches"]
    assert other["item_price_cents"] == 10000
    assert other["total_before_tax_cents"] == 15000


def test_title_fallback_after_identifier_and_model_discovery_fail_to_verify():
    searches = []

    def handler(request):
        searches.append(request.url.params["q"])
        return httpx.Response(200, json={"shopping_results": []})

    body = {"zip_code": "04240", "product": {"gtin": UPC, "brand": "Shure", "model_number": "SM58-LC",
            "title": "Shure Cardioid Microphone", "variant": "Black", "pack_count": 2}}
    payload = post(handler, body).json()
    assert searches == [UPC, "Shure SM58-LC", "Shure Cardioid Microphone Black 2-pack"]
    assert payload["best_verified_exact_offer"] is None


def test_unsupported_brand_requires_serpapi():
    response = post(lambda _: pytest.fail("No providers should be called"), SHOPPING_ONLY, fixture=False)
    assert response.status_code == 503
    assert "SERPAPI_API_KEY" in response.json()["detail"]


def test_asin_requires_configuration_with_clear_fallback():
    response = post(lambda _: pytest.fail("No providers should be called"),
                    {"asin": "B000CZ0R42", "zip_code": "10001"}, fixture=False)
    assert response.status_code == 503
    assert "product.gtin" in response.json()["detail"]


def test_asin_authentication_us_mapping_and_discovery():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.host == "api.amazon.com":
            assert parse_qs(request.content.decode())["grant_type"] == ["refresh_token"]
            return httpx.Response(200, json={"access_token": "fake-access"})
        if request.url.host == "sellingpartnerapi-na.amazon.com":
            assert request.url.path.endswith("/B000CZ0R42")
            assert request.headers["x-amz-access-token"] == "fake-access"
            market = request.url.params["marketplaceIds"]
            assert market == "ATVPDKIKX0DER"
            return httpx.Response(200, json={
                "identifiers": [{"marketplaceId": market, "identifiers": [
                    {"identifierType": "EAN", "identifier": UPC}]}],
                "summaries": [{"marketplaceId": market, "brand": "HiFiBerry", "modelNumber": "DAC2-HD",
                               "itemName": "DAC2 HD"}],
                "attributes": {"item_package_quantity": [{"value": 1, "marketplace_id": market}]},
            })
        return fixture_provider(request)

    response = post(handler, {"asin": "b000cz0r42", "zip_code": "10001"},
                    Settings("fake-serp-key", AmazonAuth("fake-id", "fake-secret", "fake-refresh")))
    assert response.status_code == 200
    assert next(r for r in requests if r.url.host == "serpapi.com").url.params["q"] == "0" + UPC
    assert response.json()["product"]["pack_count"] == 1
    assert response.json()["best_verified_exact_offer"]["item_price_cents"] == 10900


def test_total_provider_failure_and_secrets_are_sanitized(caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    credential = "fake-serp-test-credential"

    def handler(request):
        assert request.url.params["api_key"] == credential
        return httpx.Response(429, json={"error": f"Invalid subscription {credential}"})

    response = post(handler, SHOPPING_ONLY, settings=Settings(credential), fixture=False)
    assert response.status_code == 502
    assert response.json()["detail"] == "SerpApi Shopping returned HTTP 429."
    assert credential not in caplog.text
    assert credential not in response.text


def test_catalog_can_succeed_when_serpapi_fails():
    def handler(request):
        return httpx.Response(503) if request.url.host == "serpapi.com" else fixture_provider(request)

    payload = post(handler).json()
    assert payload["best_verified_exact_offer"]["total_before_tax_cents"] == 14700
    assert "SerpApi Shopping returned HTTP 503." in payload["warnings"]


def test_shopping_success_and_store_failure_keeps_candidate():
    def handler(request):
        if request.url.params["engine"] == "google_immersive_product":
            return httpx.Response(500)
        return httpx.Response(200, json={"shopping_results": [{
            **row("https://www.google.com/search?q=dac2"), "immersive_product_page_token": "fixture"}]})

    response = post(handler, SHOPPING_ONLY)
    assert response.status_code == 200
    payload = response.json()
    assert payload["best_verified_exact_offer"] is None
    assert len(payload["unverified_candidates"]) == 1
    assert payload["warnings"] == ["SerpApi Stores returned HTTP 500."]


def test_serpapi_completed_empty_search_is_not_an_outage():
    response = post(lambda _: httpx.Response(200, json={
        "search_metadata": {"status": "Success"},
        "error": "Google hasn't returned any results for this query.",
    }), SHOPPING_ONLY)
    assert response.status_code == 200
    assert response.json()["best_verified_exact_offer"] is None
    assert not response.json()["warnings"]


def test_provider_call_budget():
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
            http = ProviderHTTP(client, calls=MAX_PROVIDER_CALLS)
            with pytest.raises(ProviderError, match="provider limit"):
                await http.json("Test", "GET", "https://fixture.example")

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad_body",
    [
        {"zip_code": "10001", "asin": "B000CZ0R42", "product": {"title": "Shure"}},
        {"zip_code": 10001, "product": {"title": "Shure"}},
        {"zip_code": "10001", "product": {"upc": "042406051294"}},
        {"zip_code": "10001", "product": {"upc": "042406051293", "gtin": "097855074126"}},
        {"zip_code": "10001", "product": {"title": "Shure"}, "url": "https://other.example"},
        {"zip_code": "10001", "product": {"title": "Shure"}, "amazon_reference_price_cents": 1.5},
    ],
)
def test_input_validation(bad_body):
    assert post(lambda _: pytest.fail("Invalid requests make no provider calls"), bad_body).status_code == 422


@pytest.mark.parametrize("changes,group", [
    ({"categories": [{"name": "Accessories"}]}, "rejected_candidates"),
    ({"tags": [{"name": "Factory Refurbished"}]}, "rejected_candidates"),
    ({"is_on_backorder": True}, "other_exact_matches"),
    ({"type": "variable", "has_options": True}, "unverified_candidates"),
])
def test_retailer_cannot_quote_accessories_backorders_or_unresolved_variants(changes, group):
    def handler(request):
        if request.url.path == GET_PRODUCT:
            return httpx.Response(200, json={**fixture_data("catalog.json")[0], **changes})
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": [row(URL)]})
        pytest.fail("No cart requests should be made")

    body = post(handler, SHOPPING_ONLY).json()
    assert body["best_verified_exact_offer"] is None
    assert len(body[group]) == 1
