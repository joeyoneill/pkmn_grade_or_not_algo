"""Deterministic offline fixture provider for tests and local UI development."""

from dataclasses import dataclass
from datetime import UTC, datetime

from pkmn.models import CardCatalogRecord, CardMatchCandidate, PriceQuote
from pkmn.providers.base import ProviderError


@dataclass(frozen=True)
class _MockEntry:
    provider_card_id: str
    name: str
    set_name: str
    card_number: str
    variant: str
    language: str
    ungraded_price: float
    graded_prices: dict[str, dict[str, float]]


_DEFAULT_FIXTURES: tuple[_MockEntry, ...] = (
    _MockEntry(
        provider_card_id="mock-mewtwo-gs",
        name="Mewtwo Gold Star",
        set_name="EX Holon Phantoms",
        card_number="103/110",
        variant="Holofoil",
        language="EN",
        ungraded_price=6000.0,
        graded_prices={
            "PSA": {"5": 7200.0, "6": 8600.0, "7": 10500.0, "8": 14000.0},
            "CGC": {"5": 6500.0, "6": 7800.0, "7": 9500.0, "8": 12500.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-typhlosion-jp",
        name="Typhlosion Incorrect Damage",
        set_name="Gold, Silver, New World",
        card_number="157",
        variant="Holofoil",
        language="JP",
        ungraded_price=54.0,
        graded_prices={
            "PSA": {"6": 85.0, "7": 125.0, "8": 180.0},
            "CGC": {"6": 75.0, "7": 110.0, "8": 160.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-mew-cel",
        name="Mew",
        set_name="Celebrations",
        card_number="025/025",
        variant="Holofoil",
        language="EN",
        ungraded_price=62.0,
        graded_prices={
            "PSA": {"8": 70.0, "9": 95.0, "10": 185.0},
            "CGC": {"8": 65.0, "9": 85.0, "10": 155.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-gengar-exp-rh",
        name="Gengar",
        set_name="Expedition",
        card_number="48/165",
        variant="Reverse Holo",
        language="EN",
        ungraded_price=318.0,
        graded_prices={
            "PSA": {"6": 340.0, "7": 430.0, "8": 580.0, "9": 950.0, "10": 2600.0},
            "CGC": {"6": 300.0, "7": 390.0, "8": 510.0, "9": 840.0, "10": 2100.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-gengar-exp-holo",
        name="Gengar",
        set_name="Expedition",
        card_number="48/165",
        variant="Holofoil",
        language="EN",
        ungraded_price=190.0,
        graded_prices={
            "PSA": {"6": 210.0, "7": 280.0, "8": 390.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-dragonite-exp",
        name="Dragonite",
        set_name="Expedition",
        card_number="9/165",
        variant="Holofoil",
        language="EN",
        ungraded_price=500.0,
        graded_prices={
            "PSA": {"4": 420.0, "5": 540.0, "6": 680.0, "7": 890.0, "8": 1250.0},
            "CGC": {"4": 380.0, "5": 490.0, "6": 610.0, "7": 790.0, "8": 1100.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-pichu-exp",
        name="Pichu",
        set_name="Expedition",
        card_number="32/165",
        variant="Holofoil",
        language="EN",
        ungraded_price=170.64,
        graded_prices={
            "PSA": {"6": 195.0, "7": 260.0, "8": 350.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-cool-porygon",
        name="Cool Porygon",
        set_name="Wizards Black Star Promos",
        card_number="15",
        variant="Holofoil",
        language="EN",
        ungraded_price=90.0,
        graded_prices={
            "PSA": {"8": 145.0, "9": 260.0, "10": 950.0},
            "CGC": {"8": 125.0, "9": 220.0, "10": 780.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-blastoise-exp-rh",
        name="Blastoise",
        set_name="Expedition",
        card_number="4/165",
        variant="Reverse Holo",
        language="EN",
        ungraded_price=268.07,
        graded_prices={
            "PSA": {"6": 290.0, "7": 380.0, "8": 520.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-sprigatito-pe",
        name="Sprigatito",
        set_name="Paldea Evolved",
        card_number="196/193",
        variant="Full Art",
        language="EN",
        ungraded_price=40.48,
        graded_prices={
            "PSA": {"8": 38.0, "9": 55.0, "10": 175.0},
            "CGC": {"8": 34.0, "9": 48.0, "10": 140.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-dark-weezing-1st",
        name="Dark Weezing First Edition",
        set_name="Team Rocket",
        card_number="14/82",
        variant="Holofoil",
        language="EN",
        ungraded_price=39.99,
        graded_prices={
            "PSA": {"8": 85.0, "9": 155.0, "10": 620.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-dark-weezing-unl",
        name="Dark Weezing",
        set_name="Team Rocket",
        card_number="14/82",
        variant="Holofoil",
        language="EN",
        ungraded_price=9.66,
        graded_prices={
            "PSA": {"6": 18.0, "7": 25.0, "8": 40.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-geeta-obf",
        name="Geeta",
        set_name="Obsidian Flames",
        card_number="188/197",
        variant="Holofoil",
        language="EN",
        ungraded_price=0.12,
        graded_prices={
            "PSA": {"8": 8.0, "9": 14.0, "10": 28.0},
        },
    ),
    _MockEntry(
        provider_card_id="mock-heatran-jp",
        name="Heatran",
        set_name="Shiny Star V",
        card_number="120/190",
        variant="Holofoil",
        language="JP",
        ungraded_price=0.25,
        graded_prices={
            "PSA": {"8": 6.0, "9": 12.0, "10": 24.0},
        },
    ),
)


class MockPriceProvider:
    """In-memory deterministic pricing provider for tests and offline development."""

    code: str = "mock"
    display_name: str = "Mock Provider (Offline)"
    credits_per_call: int = 1

    def __init__(self, entries: tuple[_MockEntry, ...] = _DEFAULT_FIXTURES) -> None:
        self._entries = entries
        self._by_id = {entry.provider_card_id: entry for entry in entries}
        self.search_calls: int = 0
        self.price_calls: int = 0

    def _to_quote(self, entry: _MockEntry) -> PriceQuote:
        return PriceQuote(
            provider=self.code,
            ungraded_price=entry.ungraded_price,
            graded_prices={
                grader: dict(grades) for grader, grades in entry.graded_prices.items()
            },
            fetched_at=datetime.now(UTC),
        )

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]:
        self.search_calls += 1
        query_name = card.name.strip().lower()
        query_local = card.local_number.strip().lstrip("0").lower() or "0"

        candidates: list[CardMatchCandidate] = []
        for entry in self._entries:
            entry_local = entry.card_number.split("/", 1)[0].strip().lstrip("0").lower() or "0"
            name_overlap = (
                query_name in entry.name.lower()
                or entry.name.lower() in query_name
                or any(tok in entry.name.lower() for tok in query_name.split() if len(tok) >= 4)
            )
            if name_overlap or entry_local == query_local:
                candidates.append(
                    CardMatchCandidate(
                        provider=self.code,
                        provider_card_id=entry.provider_card_id,
                        name=entry.name,
                        set_name=entry.set_name,
                        card_number=entry.card_number,
                        variant=entry.variant,
                        language=entry.language,
                        embedded_quote=self._to_quote(entry),
                    )
                )
        return candidates

    async def get_prices(
        self,
        provider_card_id: str,
        *,
        language: str = "EN",
    ) -> PriceQuote:
        del language
        self.price_calls += 1
        entry = self._by_id.get(provider_card_id)
        if entry is None:
            raise ProviderError(f"Mock card ID {provider_card_id!r} not found.")
        return self._to_quote(entry)

    async def aclose(self) -> None:
        return None
