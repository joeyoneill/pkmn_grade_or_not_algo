"""Pluggable pricing provider registry."""

from pkmn.providers.base import (
    PriceProvider,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
)
from pkmn.providers.mock import MockPriceProvider
from pkmn.providers.pokemon_price_tracker import PokemonPriceTrackerProvider
from pkmn.providers.pricecharting import PriceChartingProvider
from pkmn.providers.tcgapi import TcgApiProvider

__all__ = [
    "MockPriceProvider",
    "PokemonPriceTrackerProvider",
    "PriceChartingProvider",
    "PriceProvider",
    "ProviderAuthError",
    "ProviderError",
    "ProviderRateLimitError",
    "TcgApiProvider",
    "get_provider",
]


def get_provider(code: str, *, api_key: str | None = None) -> PriceProvider:
    """Instantiate a registered pricing provider by its ``providers.code`` slug."""
    normalized = code.strip().lower()
    if normalized == "mock":
        return MockPriceProvider()
    if normalized == "pokemon_price_tracker":
        return PokemonPriceTrackerProvider(api_key=api_key)
    if normalized == "pricecharting":
        return PriceChartingProvider(api_key=api_key)
    if normalized == "tcgapi":
        return TcgApiProvider(api_key=api_key)
    raise ValueError(
        f"Unknown pricing provider {code!r}. "
        "Available: mock, pokemon_price_tracker, pricecharting, tcgapi."
    )
