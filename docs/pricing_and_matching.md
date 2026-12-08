# Pricing Providers & Card Matching

Phase 3 decouples external pricing APIs from matching and caching so you can start on a free tier today and drop in a paid multi-grader API later without changing business logic.

---

## 1. Provider Architecture (`src/pkmn/providers/`)

Every pricing source implements the `PriceProvider` protocol in [`src/pkmn/providers/base.py`](../src/pkmn/providers/base.py):

```python
class PriceProvider(Protocol):
    code: str
    display_name: str
    credits_per_call: int

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]: ...
    async def get_prices(self, provider_card_id: str, *, language: str = "EN") -> PriceQuote: ...
    async def aclose(self) -> None: ...
```

### Registered Providers (`get_provider(code)`)

| `code` | Class | Status | Env Var | Notes |
| :--- | :--- | :--- | :--- | :--- |
| `mock` | `MockPriceProvider` | Active (offline) | — | Deterministic fixtures for tests & local UI dev (`0` network calls). |
| `pokemon_price_tracker` | `PokemonPriceTrackerProvider` | Active (MVP) | `PPT_API_KEY` | Free tier: 100 credits/day. Supports EN + JP (`language=japanese`) and eBay graded comps (`includeEbay=true`). |
| `pricecharting` | `PriceChartingProvider` | Stub (Phase 5) | `PRICECHARTING_API_KEY` | Planned paid upgrade (Legendary tier). |
| `tcgapi` | `TcgApiProvider` | Stub (Phase 5) | `TCGAPI_KEY` | Planned multi-grader upgrade (`tcgapi.dev`). |

### How `PokemonPriceTrackerProvider` Saves Credits
- Queries `GET /api/v2/cards` with `includeEbay=true` (2 credits/call: base + eBay graded data).
- Parses both `prices.market` (ungraded) and `ebay.salesByGrade` / `ebayGraded` (`psa1`–`psa10`, `cgc9_5`, `bgs95`, etc.) directly into `CardMatchCandidate.embedded_quote`, so matching + pricing a card uses **1 request instead of 2**.
- Built-in rate throttling (`min_interval_seconds=0.25`) + exponential backoff retries on HTTP `429` / `5xx`.

### Adding a New Provider Later
1. Implement `PriceProvider` in `src/pkmn/providers/<name>.py`.
2. Register it in `get_provider()` inside [`src/pkmn/providers/__init__.py`](../src/pkmn/providers/__init__.py).
3. Add its seed entry to `DEFAULT_PROVIDERS` in [`src/pkmn/db.py`](../src/pkmn/db.py) (optional — unknown provider codes are auto-inserted on first use).

---

## 2. Fuzzy Card Matching & Caching (`src/pkmn/matcher.py`)

`CardMatcher` resolves unique rows from `cards` against the active `PriceProvider` while protecting your daily API quota and manual overrides.

### Confidence Scoring (`0.0` – `100.0`)
Each candidate from `search_card()` is scored using `rapidfuzz` on normalized fields (`"Pokemon "` / `"Pokemon Japanese "` / `"EX "` prefixes stripped; leading zeros normalized on card numbers):

| Factor | Max Weight | Details |
| :--- | :---: | :--- |
| Card Name | `40` | `token_sort_ratio` on normalized names |
| Local Number | `30` | Exact match on normalized `local_number` (`025/025` == `25`) |
| Set Name | `20` | `token_sort_ratio` (with `"Promo"` matching `"*Black Star Promos"`) |
| Variant | `5` | Synonym-normalized (`Holofoil`, `Reverse Holo`, `Full Art`, `Common`) |
| Language | `5` | Exact code match (`EN`, `JP`, etc.) |

**Hard Mismatch Penalties** (prevent false positives on lookalike cards):
- **EN vs. JP mismatch:** `-35` pts
- **1st Edition vs. Unlimited mismatch:** `-25` pts *(e.g., `Dark Weezing First Edition` vs. Unlimited)*
- **Reverse Holo vs. Holofoil mismatch:** `-20` pts *(e.g., `Gengar` Expedition)*

### Match & TTL Cache Flow
1. **`match_locked = True` (manual override):** Never re-searches or overwrites the locked `provider_card_id`. Serves from `card_prices` if within `price_ttl_hours` (default `24h`), otherwise refreshes prices directly via `get_prices()`.
2. **Already matched & within TTL:** Returns immediately from SQLite (`used_cache=True`, **0 API calls**).
3. **Unmatched or switching providers:** Searches, scores candidates, and auto-matches when top score `>= auto_match_threshold` (default `80.0`). Low-confidence or missing matches return `Needs Review` / `Unmatched` with top ranked candidates for manual resolution instead of saving bad data.
