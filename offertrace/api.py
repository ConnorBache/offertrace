import os
from dataclasses import dataclass

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException

from .models import CompareRequest, CompareResponse
from .providers import AmazonAuth, ProviderError, ProviderHTTP, SerpApiTransport, USER_AGENT
from .service import compare


@dataclass(frozen=True)
class Settings:
    serpapi_key: str | None = None
    amazon: AmazonAuth | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        values = {**dotenv_values(".env", interpolate=False), **os.environ}
        amazon_values = [values.get(f"AMAZON_LWA_{suffix}")
                         for suffix in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
        client_id, client_secret, refresh_token = amazon_values
        amazon = (AmazonAuth(client_id, client_secret, refresh_token)
                  if client_id and client_secret and refresh_token else None)
        return cls(values.get("SERPAPI_API_KEY") or None, amazon)


def create_app(
    settings: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
    fixture: bool = False,
) -> FastAPI:
    app = FastAPI(title="OfferTrace", version="0.1.0", description="Compare US retail offers in USD.")
    config = settings if settings is not None else Settings.from_env()

    @app.post("/v1/compare", response_model=CompareResponse)
    async def compare_offers(request: CompareRequest) -> CompareResponse:
        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False, trust_env=False,
            transport=SerpApiTransport(config.serpapi_key, transport),
        ) as client:
            try:
                return await compare(
                    request, ProviderHTTP(client), config.amazon,
                    discovery_configured=bool(config.serpapi_key) or fixture, fixture=fixture,
                )
            except ProviderError as error:
                raise HTTPException(status_code=error.status, detail=str(error)) from None

    return app


app = create_app()
