# OfferTrace

OfferTrace finds US retail offers for an Amazon ASIN or a caller-supplied product. It ranks verified, new, in-stock exact matches by item price plus shipping before tax, in USD. The MVP works best for branded products with a GTIN or a manufacturer model number.

## Quick start

Requires Python 3.11 or newer. Install the project from the repository root and run the demo.

~~~sh
python -m pip install -e ".[test]"
python -m offertrace.demo
~~~

The demo calls the FastAPI endpoint with synthetic Shopping and HiFiBerry responses. It prints an exact offer, a two-pack, and a cheaper unverified candidate. The response has "mode": "fixture". The two-pack and its link are illustrative.

To serve the same fixture API over HTTP, start Uvicorn.

~~~sh
python -m uvicorn offertrace.demo:app
~~~

## Live setup

Run the same comparison against HiFiBerry's public catalog and shipping API without credentials.

~~~sh
python -m offertrace.demo --live
~~~

For Google Shopping discovery or Amazon ASIN lookup, copy .env.example to .env or set the equivalent environment variables. Environment variables take precedence. Keep credentials server-side.

- SERPAPI_API_KEY enables broader discovery. Requests for the HiFiBerry brand can query its public catalog directly without this key. Google Shopping cards can be expanded through Immersive Product Stores to obtain merchant links. [Google Shopping API](https://serpapi.com/google-shopping-api) · [Immersive Product Stores API](https://serpapi.com/google-immersive-product-stores)
- AMAZON_LWA_CLIENT_ID, AMAZON_LWA_CLIENT_SECRET, and AMAZON_LWA_REFRESH_TOKEN are optional. Provide all three for ASIN lookup through an authorized Amazon Selling Partner application with Catalog Items access in the US marketplace. Direct product details work independently of Amazon. [Amazon Catalog Items API](https://developer-docs.amazon.com/sp-api/reference/getcatalogitem)

~~~sh
python -m uvicorn offertrace.api:app
~~~

Browse [Swagger UI](http://127.0.0.1:8000/docs) for the generated API schema.

## Compare offers

Use POST /v1/compare with either product or asin and a five-digit US zip_code as a string. Product details accept upc or gtin, brand, model_number, title, variant, and pack_count. Supply an identifier, a brand and model number, or a title. Titles can discover candidates, and a matching identifier or brand and model is required for exact verification. Give the pack_count and variant when known. Omitted pack counts default to one selling unit unless the title states or suggests a multipack.

The first example works with both the fixture and live APIs. The GTIN-only example uses SerpApi discovery. For the supported catalog, supplying the brand and model number also covers retailer listings whose API omits a GTIN.

~~~sh
curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"product":{"brand":"HiFiBerry","model_number":"DAC2-HD","pack_count":1},"zip_code":"10001","amazon_reference_price_cents":10500}'

curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"product":{"gtin":"4260439550699"},"zip_code":"10001"}'

curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"asin":"B000CZ0R42","zip_code":"10001"}'
~~~

The same request in PowerShell uses Invoke-RestMethod.

~~~powershell
$body = @{ product = @{ brand = 'HiFiBerry'; model_number = 'DAC2-HD'; pack_count = 1 }; zip_code = '10001'; amazon_reference_price_cents = 10500 } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/v1/compare -Method Post -ContentType application/json -Body $body
~~~

The fixture response includes this exact match.

~~~json
{
  "mode": "fixture",
  "currency": "USD",
  "zip_code": "10001",
  "best_verified_exact_offer": {
    "retailer": "HiFiBerry",
    "product_url": "https://www.hifiberry.com/shop/boards/hifiberry-dac2-hd/",
    "title": "HiFiBerry DAC2 HD",
    "match": "exact",
    "source": "retailer_api",
    "item_price_cents": 10900,
    "shipping_cents": 3800,
    "total_before_tax_cents": 14700,
    "stock": "in_stock",
    "condition": "new",
    "pack_count": 1,
    "item_unit_price": {"price_cents": 10900, "units": 1},
    "observed_at": "2026-12-02T16:00:00Z",
    "reasons": [
      "Retailer brand and manufacturer model number match.",
      "Retailer listing is new and the pack count is 1.",
      "HiFiBerry quoted delivery for one purchasable pack to the supplied ZIP."
    ]
  }
}
~~~

An ASIN request returns HTTP 503 if the Amazon provider is missing.

~~~json
{
  "detail": "ASIN lookup is not configured. Supply product.upc, product.gtin, or product.brand and product.model_number. A title can be used for discovery."
}
~~~

## What verified means

- HiFiBerry is the single verification adapter. It reads simple, own-brand listings from the retailer's WooCommerce Store API. It checks the GTIN or the brand and manufacturer model, requested variant, pack count, condition, and stock. A listing describes one selling unit unless the title states or suggests a different count. Confirmed identifier, model, brand, or variant conflicts and accessory, replacement, or non-new listings go to rejected_candidates. Uncertainty goes to unverified_candidates. [WooCommerce Products API](https://developer.woocommerce.com/docs/apis/store-api/resources-endpoints/products/)
- For eligible offers the adapter opens a fresh guest cart, adds one purchasable pack, and requests a quote using the US ZIP code. It reads the before-tax item amount and the least expensive eligible delivery rate in USD. The before-tax total excludes any import taxes or duties. Shipping eligibility can change with a full street address. [WooCommerce Cart API](https://developer.woocommerce.com/docs/apis/store-api/resources-endpoints/cart/) · [HiFiBerry shipping terms](https://www.hifiberry.com/terms-of-service/)
- best_verified_exact_offer is the lowest before-tax delivered price among the checked new, in-stock exact offers. It is null if none qualifies. Other exact identities go to other_exact_matches, including items with unknown stock or shipping. Unknown fields are null. Zero shipping means the retailer returned a free delivery rate.
- Shopping data is for discovery. Its item prices are estimates, and its shipping and stock claims cannot qualify an offer. Unsupported retailer links can be returned directly when available. Retailer requests go to the fixed HiFiBerry Store API host with redirects disabled. The endpoint accepts no caller-supplied URLs.
- pack_size_comparisons shows the actual pack size and price. For example, a two-pack selling for 19901 cents has a unit price represented by {"price_cents": 19901, "units": 2}, or 9950.5 cents per unit. Only the 19901-cent pack is purchasable at that offer price.
- amazon_reference_price_cents is treated as the item price for the requested pack. Where the identity is plausible and both quantities are known, reference_comparison reports whether the offer per unit is below, equal to, or above the reference and flags a difference of at most 5%. The comparison excludes shipping. Interpreting the number as a benchmark does not imply that any retailer supplied Amazon's reference price.
- Google Shopping discovery searches by GTIN first, brand and model next, and title plus available variant and pack information if needed. Results are deduplicated. A request can make up to 22 provider calls, including up to two retailer shipping quotes of three calls each. Calls have a six-second timeout within a shared 25-second network deadline. SerpApi can bill up to nine calls per comparison. Partial provider failures appear in warnings. If no discovery provider completes successfully, the endpoint returns an upstream error.

## Tests

~~~sh
python -m pytest
~~~

CI runs tests and the fixture demo without provider credentials. The --live demo checks the real [HiFiBerry DAC2 HD listing](https://www.hifiberry.com/shop/boards/hifiberry-dac2-hd/) and shipping to ZIP 10001. A live Google Shopping check requires SerpApi credentials. A live ASIN check requires an authorized SP-API application.

MIT licensed. See [LICENSE](LICENSE).
