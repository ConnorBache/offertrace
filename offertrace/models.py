import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
Money = Annotated[int, Field(strict=True, ge=0, le=100_000_000)]
PackCount = Annotated[int, Field(strict=True, ge=1, le=1000)]
Stock = Literal["in_stock", "out_of_stock", "backorder", "preorder", "in_store_only"]
Condition = Literal["new", "used", "refurbished", "open_box", "damaged"]
Match = Literal["exact", "pack_size", "unverified", "rejected"]


def gtin_key(value: str) -> str:
    """Validate the GS1 check digit and normalize UPC/EAN zero padding."""
    digits = value.replace(" ", "").replace("-", "")
    if len(digits) not in (8, 12, 13, 14) or not re.fullmatch(r"[0-9]+", digits):
        raise ValueError("Expected a GTIN-8, UPC-A, EAN-13, or GTIN-14")
    if not any(char != "0" for char in digits):
        raise ValueError("GTIN cannot consist entirely of zeroes")
    check_sum = sum(int(char) * (3 if i % 2 == 0 else 1)
                    for i, char in enumerate(reversed(digits[:-1])))
    if int(digits[-1]) != (-check_sum) % 10:
        raise ValueError("Invalid GTIN check digit")
    return digits.zfill(14)


class ProductDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upc: Text | None = None
    gtin: Text | None = None
    brand: Text | None = None
    model_number: Text | None = None
    title: Text | None = None
    variant: Text | None = None
    pack_count: PackCount | None = None

    @field_validator("upc", "gtin")
    @classmethod
    def validate_gtin(cls, value: str | None) -> str | None:
        if value is not None:
            gtin_key(value)
            return value.replace(" ", "").replace("-", "")
        return None

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.upc and self.gtin and gtin_key(self.upc) != gtin_key(self.gtin):
            raise ValueError("upc and gtin identify different products")
        if not (self.identifier or (self.brand and self.model_number) or self.title):
            raise ValueError("Supply a UPC/GTIN, a brand and model_number, or a title")
        return self

    @property
    def identifier(self) -> str | None:
        return self.upc or self.gtin


class CompareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asin: Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True,
                                           pattern=r"^[A-Za-z0-9]{10}$")] | None = None
    product: ProductDetails | None = None
    zip_code: Annotated[str, StringConstraints(pattern=r"^[0-9]{5}$")]
    amazon_reference_price_cents: Money | None = None

    @model_validator(mode="after")
    def validate_choice(self) -> Self:
        if (self.asin is None) == (self.product is None):
            raise ValueError("Supply either asin or product")
        return self


class UnitPrice(BaseModel):
    """An exact fraction in cents per unit. The numerator is the whole pack price."""

    price_cents: int
    units: int


class ReferenceComparison(BaseModel):
    amazon_item_unit_price: UnitPrice
    offer_item_unit_price: UnitPrice
    relation: Literal["below", "equal", "above"]
    within_five_percent: bool
    explanation: str


class OfferResult(BaseModel):
    retailer: str
    product_url: str | None
    title: str | None
    match: Match
    source: Literal["retailer_page", "shopping_search"]
    item_price_cents: int | None
    shipping_cents: int | None
    total_before_tax_cents: int | None
    stock: Stock | None
    condition: Condition | None
    pack_count: int | None
    item_unit_price: UnitPrice | None
    observed_at: datetime
    reasons: list[str]
    reference_comparison: ReferenceComparison | None


class CompareResponse(BaseModel):
    mode: Literal["live", "fixture"]
    currency: Literal["USD"] = "USD"
    zip_code: str
    product: ProductDetails
    best_verified_exact_offer: OfferResult | None
    other_exact_matches: list[OfferResult]
    pack_size_comparisons: list[OfferResult]
    unverified_candidates: list[OfferResult]
    rejected_candidates: list[OfferResult]
    warnings: list[str]
