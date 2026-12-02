# OfferTrace

OfferTrace finds US retail offers for an Amazon ASIN or a caller-supplied product. It ranks verified, new, in-stock exact matches by item price plus shipping before tax, in USD. The MVP works best for branded products with a GTIN or a manufacturer model number.

## Quick start

Requires Python 3.11 or newer. Install the project from the repository root and run the demo.

~~~sh
python -m pip install -e ".[test]"
python -m offertrace.demo
~~~

The demo calls the FastAPI endpoint in process with synthetic Shopping, Stores, and Sweetwater responses. It prints an exact offer, a two-pack, and a cheaper unverified candidate. The response has "mode": "fixture", and the prices are illustrative.

To serve the same fixture API over HTTP, start Uvicorn.

~~~sh
python -m uvicorn offertrace.demo:app
~~~

## Live setup

Copy .env.example to .env or set the equivalent environment variables. Environment variables take precedence. Keep credentials server-side.

- SERPAPI_API_KEY is required for live discovery. Google Shopping cards can be expanded through the Immersive Product Stores API to obtain merchant links. [Google Shopping API](https://serpapi.com/google-shopping-api) · [Immersive Product Stores API](https://serpapi.com/google-immersive-product-stores)
- AMAZON_LWA_CLIENT_ID, AMAZON_LWA_CLIENT_SECRET, and AMAZON_LWA_REFRESH_TOKEN are optional. Provide all three for ASIN lookup through an authorized Amazon Selling Partner application with Catalog Items access in the US marketplace. Direct product details work independently of Amazon. [Amazon Catalog Items API](https://developer-docs.amazon.com/sp-api/reference/getcatalogitem)

~~~sh
python -m uvicorn offertrace.api:app
~~~

Browse [Swagger UI](http://127.0.0.1:8000/docs) for the generated API schema.

## Compare offers

Use POST /v1/compare with either product or asin and a five-digit US zip_code as a string. Product details accept upc or gtin, brand, model_number, title, variant, and pack_count. Supply an identifier, a brand and model number, or a title. Titles can discover candidates, and a matching identifier or brand and model is required for exact verification. Give the pack_count and variant when known. Omitted pack counts default to one selling unit unless the title states or suggests a multipack.

The first example also works with the fixture API.

~~~sh
curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"product":{"brand":"Shure","model_number":"SM58-LC","pack_count":1},"zip_code":"10001","amazon_reference_price_cents":9000}'

curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"product":{"upc":"042406051293"},"zip_code":"10001"}'

curl -sS http://127.0.0.1:8000/v1/compare \
  --json '{"asin":"B000CZ0R42","zip_code":"10001"}'
~~~

The same request in PowerShell uses Invoke-RestMethod.

~~~powershell
$body = @{ product = @{ brand = 'Shure'; model_number = 'SM58-LC'; pack_count = 1 }; zip_code = '10001'; amazon_reference_price_cents = 9000 } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8000/v1/compare -Method Post -ContentType application/json -Body $body
~~~

The fixture response includes this exact match.

~~~json
{
  "mode": "fixture",
  "currency": "USD",
  "zip_code": "10001",
  "best_verified_exact_offer": {
    "retailer": "Sweetwater",
    "product_url": "https://www.sweetwater.com/store/detail/SM58--shure-sm58-cardioid-dynamic-vocal-microphone",
    "title": "SM58 Cardioid Dynamic Vocal Microphone",
    "match": "exact",
    "source": "retailer_page",
    "item_price_cents": 8900,
    "shipping_cents": 0,
    "total_before_tax_cents": 8900,
    "stock": "in_stock",
    "condition": "new",
    "pack_count": 1,
    "item_unit_price": {"price_cents": 8900, "units": 1},
    "observed_at": "2026-12-02T16:00:00Z",
    "reasons": [
      "Retailer brand and manufacturer model number match.",
      "Retailer listing is new and the pack count is 1.",
      "Retailer publishes a shipping rate covering the supplied ZIP region."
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

- Sweetwater is the single verification adapter. It reads first-party Product and Offer JSON-LD from allowlisted product pages. It checks a GTIN or brand and manufacturer model, requested variant, pack count, condition, and offer terms. A regular product page describes one selling unit unless the page states or suggests a different count. A pack with one repeated component can be compared when the corresponding single-unit listing is also verified. Confirmed identifier, model, brand, or variant conflicts and accessory, replacement, or non-new listings go to rejected_candidates. Uncertainty goes to unverified_candidates.
- best_verified_exact_offer is the lowest known before-tax delivered price among the checked new, in-stock exact offers. It is null if none qualifies. Other exact identities go to other_exact_matches, including items with unknown stock or shipping. Unknown fields are null, and zero shipping means a retailer actually publishes a free rate for the applicable region. Nationwide Sweetwater rates are scoped to contiguous-US ZIP prefixes. The adapter does not check street-address eligibility or stock at checkout. [Sweetwater shipping policy](https://www.sweetwater.com/about/free-shipping/)
- Shopping data is for discovery. Its item prices are estimates, and its shipping and stock claims cannot qualify an offer. Unsupported retailer links can be returned directly when available. The API only fetches known Sweetwater product paths, with redirects disabled. It accepts no caller-supplied fetch URLs.
- pack_size_comparisons shows the actual pack size and price. For example, a two-pack selling for 17401 cents has a unit price represented by {"price_cents": 17401, "units": 2}, or 8700.5 cents per unit. Only the 17401-cent pack is purchasable at that offer price.
- amazon_reference_price_cents is treated as the item price for the requested pack. Where the identity is plausible and both quantities are known, reference_comparison reports whether the offer per unit is below, equal to, or above the reference and flags a difference of at most 5%. The comparison excludes shipping. Interpreting the number as a benchmark does not imply that any retailer supplied Amazon's reference price.
- Discovery searches by GTIN first, brand and model next, and title plus available variant and pack information if needed. Results are deduplicated. A request can make up to three Shopping searches, six Stores lookups, six retailer checks, and two Amazon calls, with a six-second limit per call and a shared 25-second network deadline. SerpApi can bill up to nine calls per comparison. Partial provider failures appear in warnings. If every Shopping search fails, the endpoint returns an upstream error rather than an apparently empty comparison.

## Tests

~~~sh
python -m pytest
~~~

The tests and demo use fixtures or in-process HTTP transports, so CI needs no provider credentials. The live Sweetwater path can be checked without a paid key using the public [Shure SM58 listing](https://www.sweetwater.com/store/detail/SM58--shure-sm58-cardioid-dynamic-vocal-microphone). A live end-to-end discovery check requires SerpApi credentials. A live ASIN check also requires an authorized SP-API application.

MIT licensed. See [LICENSE](LICENSE).
