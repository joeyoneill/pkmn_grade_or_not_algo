"""Pricing provider protocol, errors, and provider registry."""

from typing import Protocol, runtime_checkable

from pkmn.models import CardCatalogRecord, CardMatchCandidate, PriceQuote


class ProviderError(RuntimeError):
    """Base error raised by pricing providers."""


class ProviderAuthError(ProviderError):
    """Raised when an API key is missing, invalid, or unauthorized."""


class ProviderRateLimitError(ProviderError):
    """Raised when a pricing provider's rate limit or daily quota is exceeded."""


@runtime_checkable
class PriceProvider(Protocol):
    """Protocol that every pricing provider must implement."""

    code: str
    display_name: str
    credits_per_call: int

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]:
        """Search the provider's catalog for matching card candidates."""
        ...

    async def get_prices(
        self,
        provider_card_id: str,
        *,
        language: str = "EN",
    ) -> PriceQuote:
        """Fetch current ungraded and graded market prices for a provider card ID."""
        ...

    async def aclose(self) -> None:
        """Release any open HTTP clients or resources."""
        ...
