"""Try the comparison endpoint with fixtures or the live HiFiBerry Store API."""

import argparse
import asyncio
import json
from importlib.resources import files

import httpx

from .api import Settings, create_app
from .providers import HIFIBERRY_HOST

DEMO_REQUEST = {
    "product": {"brand": "HiFiBerry", "model_number": "DAC2-HD", "pack_count": 1},
    "zip_code": "10001",
    "amazon_reference_price_cents": 10500,
}


def fixture_data(filename: str):
    return json.loads(files("offertrace").joinpath("fixtures", filename).read_text(encoding="utf-8"))


def fixture_provider(request: httpx.Request) -> httpx.Response:
    if request.url.host == "serpapi.com":
        if request.url.params.get("engine") == "google_immersive_product":
            return httpx.Response(200, json=fixture_data("stores.json"))
        if request.url.params.get("q") == "HiFiBerry DAC2-HD":
            return httpx.Response(200, json=fixture_data("shopping.json"))
        return httpx.Response(200, json={"shopping_results": []})
    if request.url.host == HIFIBERRY_HOST:
        catalog = fixture_data("catalog.json")
        path = request.url.path.removeprefix("/wp-json/wc/store/v1")
        if path == "/products":
            sku = request.url.params.get("sku", "")
            return httpx.Response(200, json=[row for row in catalog if row["sku"] == sku.lower()])
        if path.startswith("/products/"):
            if row := next((row for row in catalog if row["slug"] == path.rsplit("/", 1)[-1]), None):
                return httpx.Response(200, json=row)
        if path == "/cart":
            return httpx.Response(200, json={"items": []}, headers={"Cart-Token": "fixture-cart"})
        if path == "/cart/add-item":
            product = json.loads(request.content)
            return httpx.Response(201, json={"items": [product]},
                                  headers={"Cart-Token": f"fixture-cart-{product['id']}"})
        if path == "/cart/update-customer":
            product_id = int(request.headers["Cart-Token"].rsplit("-", 1)[-1])
            product = next(row for row in catalog if row["id"] == product_id)
            zipcode = json.loads(request.content)["shipping_address"]["postcode"]
            result = fixture_data("cart.json")
            if zipcode != "10001":
                result["shipping_rates"] = []
            prices = product["prices"]
            result["items"] = [{"id": product_id, "quantity": 1,
                                "totals": {**prices, "line_total": prices["price"]}}]
            return httpx.Response(200, json=result)
    return httpx.Response(404)


app = create_app(Settings(), transport=httpx.MockTransport(fixture_provider), fixture=True)


async def run_demo(live: bool) -> None:
    selected_app = create_app(Settings()) if live else app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=selected_app), base_url="http://demo") as client:
        response = await client.post("/v1/compare", json=DEMO_REQUEST)
        response.raise_for_status()
        body = response.json()
        print(json.dumps(body, indent=2))
        if body["best_verified_exact_offer"] is None or (not live and not body["pack_size_comparisons"]):
            raise SystemExit("The comparison did not find the expected offers.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use only HiFiBerry's public catalog and shipping API.")
    asyncio.run(run_demo(parser.parse_args().live))
