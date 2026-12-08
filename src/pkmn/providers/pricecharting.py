"""Stub provider for PriceCharting API (future paid upgrade — Legendary tier)."""

import os

from pkmn.models import CardCatalogRecord, CardMatchCandidate, PriceQuote


class PriceChartingProvider:
    """Placeholder provider for PriceCharting Legendary API (`PRICECHARTING_API_KEY`)."""

    code: str = "pricecharting"
    display_name: str = "PriceCharting (Paid Upgrade — Stub)"
    credits_per_call: int = 1

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key or os.getenv("PRICECHARTING_API_KEY")

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]:
        del card
        raise NotImplementedError(
            "PriceChartingProvider is a Phase 5 stub. Set PRICECHARTING_API_KEY and implement "
            "`/api/products` + `/api/product` once upgrading to PriceCharting Legendary."
        )

    async def get_prices(
        self,
        provider_card_id: str,
        *,
        language: str = "EN",
    ) -> PriceQuote:
        del provider_card_id, language
        raise NotImplementedError(
            "PriceChartingProvider is a Phase 5 stub. Implement `/api/product` lookup when ready."
        )

    async def aclose(self) -> None:
        return None
