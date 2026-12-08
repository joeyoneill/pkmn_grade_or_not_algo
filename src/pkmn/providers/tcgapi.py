"""Stub provider for TCG API (`tcgapi.dev`) — future multi-grader upgrade."""

import os

from pkmn.models import CardCatalogRecord, CardMatchCandidate, PriceQuote


class TcgApiProvider:
    """Placeholder provider for `tcgapi.dev` (`TCGAPI_KEY`)."""

    code: str = "tcgapi"
    display_name: str = "TCG API (Paid Upgrade — Stub)"
    credits_per_call: int = 1

    def __init__(self, api_key: str | None = None) -> None:
        self.api_key = api_key or os.getenv("TCGAPI_KEY")

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]:
        del card
        raise NotImplementedError(
            "TcgApiProvider is a Phase 5 stub. Set TCGAPI_KEY and implement "
            "`GET /v1/search` + `GET /v1/cards/{id}/prices?include=ebay` when upgrading."
        )

    async def get_prices(
        self,
        provider_card_id: str,
        *,
        language: str = "EN",
    ) -> PriceQuote:
        del provider_card_id, language
        raise NotImplementedError(
            "TcgApiProvider is a Phase 5 stub. Implement `GET /v1/cards/{id}/prices?include=ebay`."
        )

    async def aclose(self) -> None:
        return None
