"""Run the comparison endpoint with synthetic provider responses and no network."""

import asyncio
import json
from importlib.resources import files

import httpx

from .api import Settings, create_app
from .providers import SWEETWATER_HOST
from .sweetwater import listing_key

DEMO_REQUEST = {
    "product": {"brand": "Shure", "model_number": "SM58-LC", "pack_count": 1},
    "zip_code": "10001",
    "amazon_reference_price_cents": 9000,
}


def fixture_provider(request: httpx.Request) -> httpx.Response:
    fixtures = files("offertrace").joinpath("fixtures")
    if request.url.host == "serpapi.com":
        if request.url.params.get("engine") == "google_immersive_product":
            return httpx.Response(200, content=fixtures.joinpath("stores.json").read_bytes())
        if request.url.params.get("q") == "Shure SM58-LC":
            return httpx.Response(200, content=fixtures.joinpath("shopping.json").read_bytes())
        return httpx.Response(200, json={"shopping_results": []})
    if request.url.host == SWEETWATER_HOST:
        page = {"sm58": "SM58.html", "sm58-2pk": "SM58-2pk.html"}.get(listing_key(str(request.url)))
        if page:
            return httpx.Response(200, content=fixtures.joinpath(page).read_bytes())
    return httpx.Response(404)


app = create_app(Settings(), transport=httpx.MockTransport(fixture_provider), fixture=True)


async def run_demo() -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://demo") as client:
        response = await client.post("/v1/compare", json=DEMO_REQUEST)
        response.raise_for_status()
        body = response.json()
        if body["best_verified_exact_offer"] is None or not body["pack_size_comparisons"]:
            raise RuntimeError("The fixture demo did not find the expected offers.")
        print(json.dumps(body, indent=2))


if __name__ == "__main__":
    asyncio.run(run_demo())
