"""Tests for rapidfuzz card matching, TTL caching, lock safety, and PPT API parsing."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from pkmn.db import Database
from pkmn.ingest import ingest_csv_to_db
from pkmn.matcher import (
    CardMatcher,
    normalize_local_number,
    normalize_set_name,
    rank_candidates,
    score_candidate,
)
from pkmn.models import CardCatalogRecord, CardMatchCandidate, MatchStatus, PriceQuote
from pkmn.providers import (
    MockPriceProvider,
    PokemonPriceTrackerProvider,
    ProviderAuthError,
    get_provider,
)
from pkmn.providers.pokemon_price_tracker import parse_grade_key

SAMPLE_CSV = Path(__file__).resolve().parents[1] / "data" / "pkmn_slabs_box_sheet.csv"


def _make_card(**overrides: object) -> CardCatalogRecord:
    base: dict[str, object] = {
        "card_id": 1,
        "card_number": "103/110",
        "local_number": "103",
        "printed_total": "110",
        "name": "Mewtwo Gold Star",
        "set_id": 1,
        "set_name": "Pokemon Holon Phantoms",
        "canonical_set_name": None,
        "variant": "Holofoil",
        "language_code": "EN",
        "language_name": "English",
    }
    base.update(overrides)
    return CardCatalogRecord.model_validate(base)


def test_normalization_helpers() -> None:
    assert normalize_set_name("Pokemon Holon Phantoms") == "holon phantoms"
    assert normalize_set_name("EX Holon Phantoms") == "holon phantoms"
    assert (
        normalize_set_name("Pokemon Japanese Gold, Silver, New World")
        == "gold silver new world"
    )
    assert normalize_local_number("025/025") == "25"
    assert normalize_local_number("007/025") == "7"
    assert normalize_local_number("H7/H32") == "h7"
    assert normalize_local_number("SWSH144") == "swsh144"


def test_score_candidate_handles_editions_variants_promos_and_languages() -> None:
    # Exact match across "Pokemon " vs "EX " prefix
    mewtwo = _make_card()
    mewtwo_cand = CardMatchCandidate(
        provider="mock",
        provider_card_id="1",
        name="Mewtwo Gold Star",
        set_name="EX Holon Phantoms",
        card_number="103/110",
        variant="Holofoil",
        language="EN",
    )
    assert score_candidate(mewtwo, mewtwo_cand) == 100.0

    # Promo matching ("Pokemon Promo" -> "Wizards Black Star Promos")
    porygon = _make_card(
        card_number="15",
        local_number="15",
        printed_total=None,
        name="Cool Porygon",
        set_name="Pokemon Promo",
    )
    porygon_cand = CardMatchCandidate(
        provider="mock",
        provider_card_id="2",
        name="Cool Porygon",
        set_name="Wizards Black Star Promos",
        card_number="15",
        variant="Holofoil",
        language="EN",
    )
    assert score_candidate(porygon, porygon_cand) == 100.0

    # First Edition vs Unlimited distinction
    weezing_1st = _make_card(
        card_number="14/82",
        local_number="14",
        printed_total="82",
        name="Dark Weezing First Edition",
        set_name="Pokemon Team Rocket",
    )
    cand_1st = CardMatchCandidate(
        provider="mock",
        provider_card_id="w1",
        name="Dark Weezing First Edition",
        set_name="Team Rocket",
        card_number="14/82",
        variant="Holofoil",
        language="EN",
    )
    cand_unl = CardMatchCandidate(
        provider="mock",
        provider_card_id="w2",
        name="Dark Weezing",
        set_name="Team Rocket",
        card_number="14/82",
        variant="Holofoil",
        language="EN",
    )
    ranked_weezing = rank_candidates(weezing_1st, [cand_unl, cand_1st])
    assert ranked_weezing[0].candidate.provider_card_id == "w1"
    assert ranked_weezing[0].confidence == 100.0
    assert ranked_weezing[1].confidence < 75.0

    # Reverse Holo vs Holofoil distinction
    gengar_rh = _make_card(
        card_number="48/165",
        local_number="48",
        printed_total="165",
        name="Gengar",
        set_name="Pokemon Expedition",
        variant="Reverse Holo",
    )
    cand_rh = CardMatchCandidate(
        provider="mock",
        provider_card_id="g-rh",
        name="Gengar",
        set_name="Expedition",
        card_number="48/165",
        variant="Reverse Holo",
        language="EN",
    )
    cand_holo = CardMatchCandidate(
        provider="mock",
        provider_card_id="g-h",
        name="Gengar",
        set_name="Expedition",
        card_number="48/165",
        variant="Holofoil",
        language="EN",
    )
    ranked_gengar = rank_candidates(gengar_rh, [cand_holo, cand_rh])
    assert ranked_gengar[0].candidate.provider_card_id == "g-rh"
    assert ranked_gengar[0].confidence == 100.0
    assert ranked_gengar[1].confidence < 80.0

    # Language mismatch (EN vs JP) penalized below auto-match threshold
    jp_mismatch = mewtwo_cand.model_copy(update={"language": "JP"})
    assert score_candidate(mewtwo, jp_mismatch) < 65.0


def test_matcher_ttl_cache_and_match_lock_with_mock_provider(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()
    ingest_csv_to_db(SAMPLE_CSV, db)

    provider = MockPriceProvider()
    matcher = CardMatcher(db, provider, auto_match_threshold=80.0, price_ttl_hours=24.0)

    catalog = db.list_catalog_cards(owner_id=1)
    gengar = next(c for c in catalog if c.name == "Gengar")
    armarouge = next(c for c in catalog if c.name == "Armarouge")

    # 1. Initial match uses search_card + embedded_quote (1 search call, 0 separate price calls)
    first = asyncio.run(matcher.match_and_price_card(gengar))
    assert first.status == MatchStatus.MATCHED
    assert first.confidence == 100.0
    assert first.used_cache is False
    assert first.matched_candidate is not None
    assert first.matched_candidate.provider_card_id == "mock-gengar-exp-rh"
    assert first.quote is not None and first.quote.ungraded_price == 318.0
    assert provider.search_calls == 1
    assert provider.price_calls == 0

    # 2. Second run within TTL hits SQLite cache with ZERO provider calls
    gengar_reloaded = next(c for c in db.list_catalog_cards(owner_id=1) if c.name == "Gengar")
    second = asyncio.run(matcher.match_and_price_card(gengar_reloaded))
    assert second.status == MatchStatus.MATCHED
    assert second.used_cache is True
    assert provider.search_calls == 1
    assert provider.price_calls == 0

    # 3. force_refresh calls get_prices directly (no re-search)
    refreshed = asyncio.run(matcher.match_and_price_card(gengar_reloaded, force_refresh=True))
    assert refreshed.used_cache is False
    assert provider.search_calls == 1
    assert provider.price_calls == 1

    # 4. Expired TTL also refreshes via get_prices
    old_quote = PriceQuote(
        provider="mock",
        ungraded_price=299.0,
        fetched_at=datetime.now(UTC) - timedelta(hours=72),
    )
    with db.connect() as conn:
        conn.execute("DELETE FROM card_prices WHERE card_id = ?", (gengar.card_id,))
    db.save_price_quote(gengar.card_id, old_quote)

    after_ttl = asyncio.run(matcher.match_and_price_card(gengar_reloaded))
    assert after_ttl.used_cache is False
    assert after_ttl.quote is not None and after_ttl.quote.ungraded_price == 318.0
    assert provider.search_calls == 1
    assert provider.price_calls == 2

    # 5. Locked card never searches, even when refreshing
    db.set_card_match(
        gengar.card_id,
        provider="mock",
        provider_card_id="mock-gengar-exp-rh",
        confidence=100.0,
        locked=True,
    )
    gengar_locked = next(c for c in db.list_catalog_cards(owner_id=1) if c.name == "Gengar")
    locked_res = asyncio.run(matcher.match_and_price_card(gengar_locked))
    assert locked_res.status == MatchStatus.LOCKED
    assert locked_res.used_cache is True
    assert provider.search_calls == 1

    # 6. Unknown/typo card (Armarouge / Pokemon Pitch Black) stays UNMATCHED cleanly
    miss = asyncio.run(matcher.match_and_price_card(armarouge))
    assert miss.status == MatchStatus.UNMATCHED
    assert miss.quote is None


def test_parse_grade_key_and_ppt_provider_mock_transport() -> None:
    assert parse_grade_key("psa10") == ("PSA", "10")
    assert parse_grade_key("cgc9_5") == ("CGC", "9.5")
    assert parse_grade_key("bgs95") == ("BGS", "9.5")
    assert parse_grade_key("PSA 8") == ("PSA", "8")
    assert parse_grade_key("invalid") is None

    calls = {"count": 0, "last_params": {}, "last_auth": ""}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        calls["last_params"] = dict(request.url.params)
        calls["last_auth"] = request.headers.get("Authorization", "")
        # Simulate transient 429 on first attempt to verify retry logic
        if calls["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "tcgPlayerId": "246758",
                        "name": "Heatran",
                        "setName": "Shiny Star V",
                        "cardNumber": "120/190",
                        "prices": {"market": 0.45, "primaryPrinting": "Holofoil"},
                        "ebay": {
                            "salesByGrade": {
                                "psa9": {"medianPrice": 15.0, "count": 12},
                                "psa10": {"medianPrice": 32.5, "count": 40},
                                "cgc9_5": {"averagePrice": 18.0, "count": 4},
                            }
                        },
                        "ebayGraded": {"bgs": {"bgs95": 24.0}},
                    }
                ],
                "metadata": {"apiCallsConsumed": {"total": 2}},
            },
        )

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport)
    provider = PokemonPriceTrackerProvider(
        api_key="test-secret-key",
        min_interval_seconds=0.0,
        client=client,
    )

    jp_card = _make_card(
        card_number="120/190",
        local_number="120",
        printed_total="190",
        name="Heatran",
        set_name="Pokemon Japanese Shiny Star V",
        language_code="JP",
        language_name="Japanese",
    )

    candidates = asyncio.run(provider.search_card(jp_card))
    asyncio.run(client.aclose())

    assert calls["count"] == 2  # 1 retry after 429
    assert calls["last_auth"] == "Bearer test-secret-key"
    assert calls["last_params"]["language"] == "japanese"
    assert calls["last_params"]["includeEbay"] == "true"
    assert provider.last_credits_consumed == 2

    assert len(candidates) == 1
    cand = candidates[0]
    assert cand.provider_card_id == "246758"
    assert cand.language == "JP"
    assert cand.embedded_quote is not None
    assert cand.embedded_quote.ungraded_price == 0.45
    assert cand.embedded_quote.graded_prices["PSA"]["9"] == 15.0
    assert cand.embedded_quote.graded_prices["PSA"]["10"] == 32.5
    assert cand.embedded_quote.graded_prices["CGC"]["9.5"] == 18.0
    assert cand.embedded_quote.graded_prices["BGS"]["9.5"] == 24.0


def test_ppt_auth_error_and_provider_registry() -> None:
    def reject(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    client = httpx.AsyncClient(transport=httpx.MockTransport(reject))
    provider = PokemonPriceTrackerProvider(
        api_key="bad-key",
        min_interval_seconds=0.0,
        client=client,
    )
    with pytest.raises(ProviderAuthError):
        asyncio.run(provider.get_prices("12345"))
    asyncio.run(client.aclose())

    assert get_provider("mock").code == "mock"
    assert get_provider("pokemon_price_tracker", api_key="k").code == "pokemon_price_tracker"
    with pytest.raises(NotImplementedError):
        asyncio.run(get_provider("pricecharting").get_prices("123"))
    with pytest.raises(NotImplementedError):
        asyncio.run(get_provider("tcgapi").get_prices("123"))
