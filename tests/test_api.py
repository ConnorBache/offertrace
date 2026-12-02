import asyncio
import json
import logging
from importlib.resources import files
from urllib.parse import parse_qs

import httpx
import pytest

from offertrace.api import Settings, create_app
from offertrace.demo import DEMO_REQUEST, app as demo_app, fixture_provider
from offertrace.providers import AmazonAuth, ProviderError, ProviderHTTP
from offertrace.sweetwater import parse_page

URL = "https://www.sweetwater.com/store/detail/SM58--shure-sm58-cardioid-dynamic-vocal-microphone"


def post(handler=None, body=None, settings=None, fixture=True):
    app = demo_app if handler is None else create_app(
        settings or Settings(), transport=httpx.MockTransport(handler), fixture=fixture,
    )

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/v1/compare", json=DEMO_REQUEST if body is None else body)

    return asyncio.run(run())


def row(link, title="Shure SM58-LC Cardioid Dynamic Vocal Microphone", source="Sweetwater"):
    return {"source": source, "title": title, "product_link": link, "price": "$9.95",
            "extracted_price": 9.95}


def page(price=89):
    return files("offertrace").joinpath("fixtures/SM58.html").read_text(encoding="utf-8").replace(
        '"price": 89.00', f'"price": {price}',
    )


def test_fixture_endpoint():
    response = post()
    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "fixture"
    best = payload["best_verified_exact_offer"]
    assert best["product_url"] == URL
    assert best["item_price_cents"] == 8900  # Verified price replaces the $94 snippet.
    assert best["stock"] == "in_stock"
    assert best["observed_at"].endswith("Z")
    assert not payload["other_exact_matches"]
    pack, = payload["pack_size_comparisons"]
    assert pack["item_price_cents"] == 17401
    assert pack["item_unit_price"] == {"price_cents": 17401, "units": 2}
    assert pack["reference_comparison"]["within_five_percent"] is True
    candidate, = payload["unverified_candidates"]
    assert candidate["item_price_cents"] == 8800
    assert candidate["source"] == "shopping_search"
    assert candidate["shipping_cents"] is None
    assert candidate["stock"] is None


def test_a_zip_with_unknown_shipping_cannot_produce_a_winner():
    response = post(fixture_provider, {**DEMO_REQUEST, "zip_code": "99501"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["best_verified_exact_offer"] is None
    exact, = payload["other_exact_matches"]
    assert exact["item_price_cents"] == 8900
    assert exact["shipping_cents"] is None
    assert exact["total_before_tax_cents"] is None


def test_a_snippet_never_wins_and_amazon_and_google_wrappers_are_not_direct_links():
    rows = [
        row("https://www.google.com/search?q=Shure", source="Music Store"),
        row("https://www.amazon.com/dp/B000CZ0R42", source="Other Store"),
        row("https://shop.example/product/SM58", source="Amazon.com"),
    ]
    payload = post(lambda _: httpx.Response(200, json={"shopping_results": rows})).json()
    assert payload["best_verified_exact_offer"] is None
    candidate, = payload["unverified_candidates"]
    assert candidate["product_url"] is None
    assert candidate["total_before_tax_cents"] is None


def test_shopping_and_retailer_duplicates_are_checked_once():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.host == "serpapi.com":
            rows = [row(URL), row(URL + "?utm_source=test"), row(URL.replace("www.", "") + "/")]
            return httpx.Response(200, json={"shopping_results": rows})
        return httpx.Response(200, text=page())

    response = post(handler, {
        "zip_code": "10001",
        "product": {"upc": "042406051293", "brand": "Shure", "model_number": "SM58-LC",
                    "title": "Shure SM58 Cardioid Dynamic Vocal Microphone"},
    })
    assert response.status_code == 200
    assert seen.count(URL) == 1
    assert response.json()["best_verified_exact_offer"]["product_url"] == URL
    assert not response.json()["other_exact_matches"]
    assert not response.json()["unverified_candidates"]
    assert "q=042406051293" in seen[0]
    assert "q=Shure+SM58-LC" in seen[2]
    assert len(seen) == 3


def test_only_allowed_product_paths_are_fetched_and_redirects_stay_unverified():
    calls = []
    rows = [row(URL), row(URL + "?condition=used"),
            row("https://www.sweetwater.com.example/store/detail/SM58--a"),
            row("https://www.sweetwater.com/store/search?q=SM58")]

    def handler(request):
        calls.append(request.url.host)
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": rows})
        return httpx.Response(302, headers={"Location": "https://outside.example/product"})

    response = post(handler)
    assert calls == ["serpapi.com", "www.sweetwater.com"]
    assert response.json()["best_verified_exact_offer"] is None
    assert len(response.json()["unverified_candidates"]) == 4
    assert "Sweetwater returned HTTP 302." in response.json()["warnings"]


def test_cheapest_known_delivered_offer_wins_over_cheaper_item():
    second = URL.replace("/SM58--", "/second--")
    third = URL.replace("/SM58--", "/third--")

    def handler(request):
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": [row(URL), row(second), row(third)]})
        if str(request.url) == second:
            return httpx.Response(200, text=page(80).replace(URL, second).replace('"value": 0', '"value": 20'))
        if str(request.url) == third:
            return httpx.Response(200, text=page(70).replace(URL, third).replace('"addressCountry": "US"',
                                                                               '"addressCountry": "CA"'))
        return httpx.Response(200, text=page())

    response = post(handler).json()
    assert response["best_verified_exact_offer"]["product_url"] == URL
    assert [item["total_before_tax_cents"] for item in response["other_exact_matches"]] == [10000, None]


def test_title_fallback_after_identifier_and_model_discovery_fail_to_verify():
    searches = []

    def handler(request):
        query = request.url.params["q"]
        searches.append(query)
        return httpx.Response(200, json={"shopping_results": []})

    body = {"zip_code": "04240", "product": {"upc": "042406051293", "brand": "Shure",
            "model_number": "SM58-LC", "title": "Shure Cardioid Microphone", "variant": "Black",
            "pack_count": 2}}
    payload = post(handler, body).json()
    assert searches == ["042406051293", "Shure SM58-LC", "Shure Cardioid Microphone Black 2-pack"]
    assert payload["best_verified_exact_offer"] is None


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
                    {"identifierType": "UPC", "identifier": "042406051293"}]}],
                "summaries": [{"marketplaceId": market, "brand": "Shure", "modelNumber": "SM58-LC",
                               "itemName": "Shure SM58 Cardioid Dynamic Vocal Microphone"}],
                "attributes": {"item_package_quantity": [{"value": 1, "marketplace_id": market}]},
            })
        return fixture_provider(request)

    response = post(handler, {"asin": "b000cz0r42", "zip_code": "10001"},
                    Settings("fake-serp-key", AmazonAuth("fake-id", "fake-secret", "fake-refresh")))
    assert response.status_code == 200
    assert requests[2].url.params["q"] == "00042406051293"
    assert response.json()["product"]["pack_count"] == 1
    assert response.json()["best_verified_exact_offer"]["item_price_cents"] == 8900


def test_total_provider_failure_and_secrets_are_sanitized(caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    credential = "fake-serp-test-credential"

    def handler(request):
        assert request.url.params["api_key"] == credential
        return httpx.Response(429, json={"error": f"Invalid subscription {credential}"})

    response = post(handler, settings=Settings(credential), fixture=False)
    assert response.status_code == 502
    assert response.json()["detail"] == "SerpApi Shopping returned HTTP 429."
    assert credential not in caplog.text
    assert credential not in response.text


def test_shopping_success_and_store_failure_keeps_candidate():
    def handler(request):
        if request.url.params["engine"] == "google_immersive_product":
            return httpx.Response(500)
        return httpx.Response(200, json={"shopping_results": [{
            **row("https://www.google.com/search?q=shure"), "immersive_product_page_token": "fixture"}]})

    response = post(handler)
    assert response.status_code == 200
    payload = response.json()
    assert payload["best_verified_exact_offer"] is None
    assert len(payload["unverified_candidates"]) == 1
    assert payload["warnings"] == ["SerpApi Stores returned HTTP 500."]


def test_serpapi_completed_empty_search_is_not_an_outage():
    response = post(lambda _: httpx.Response(200, json={
        "search_metadata": {"status": "Success"},
        "error": "Google hasn't returned any results for this query.",
    }))
    assert response.status_code == 200
    assert response.json()["best_verified_exact_offer"] is None
    assert not response.json()["warnings"]


def test_provider_call_budget():
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
            http = ProviderHTTP(client, calls=17)
            with pytest.raises(ProviderError, match="provider limit"):
                await http.read("Test", "GET", "https://fixture.example")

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


def test_structured_shipping_with_a_condition_stays_unknown():
    html = page().replace('"shippingRate": {', '"eligibleTransactionVolume": {}, "shippingRate": {')
    assert parse_page(html, URL, "10001").shipping_cents is None
    assert parse_page(page(), URL, "10001").shipping_cents == 0


def test_structured_accessory_field_rejects_listing():
    html = page().replace('"mpn": "SM58-LC",',
                          '"mpn": "SM58-LC", "isAccessoryOrSparePartFor": {"name": "microphone"},')

    def handler(request):
        if request.url.host == "serpapi.com":
            return httpx.Response(200, json={"shopping_results": [row(URL)]})
        return httpx.Response(200, text=html)

    body = post(handler).json()
    assert body["best_verified_exact_offer"] is None
    rejected, = body["rejected_candidates"]
    assert "accessory" in rejected["reasons"][0]
