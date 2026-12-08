# Pokémon Card Grading Profitability Analyzer — Implementation Plan

## 1. Overview & Goals

Build a reusable Python library, CLI, and lightweight local Streamlit web app that takes a CSV inventory of Pokémon cards (formatted like `data/pkmn_slabs_box_sheet.csv`), looks up live **ungraded** and **graded** market prices via a pluggable pricing API, factors in grading company fees (including declared-value upcharges and shipping), and recommends which ungraded cards are profitable to grade.

### Core Capabilities
- **CSV Upload & Cleaning:** Ingest and validate inventory CSVs using **Polars**, selecting the exact 9 columns defined in `src/notebooks/data_loading.ipynb` (ignoring stale/extra columns like `UG Cost (...)`) and handling messy real-world formatting (trailing whitespace, EN/JP cards, half-grades).
- **Pluggable Pricing Providers + Local Cache:** Start with a free-tier API (**PokemonPriceTracker**, 100 credits/day) backed by a local SQLite cache, behind a clean provider interface so higher-tier APIs (PriceCharting, TCG API / TCGPlayer, etc.) can be swapped in later without changing business logic.
- **Range-Based Grading Economics:** Map each self-graded condition to its expected grade range and compute **Min / Mid / Max** projected graded values, dynamic grading fees (PSA, CGC, BGS tiers + declared-value upcharges + shipping), net profit vs. selling raw, and ROI.
- **Clear Recommendations & Portfolio Split:**
  - `Slabbed = No` → Evaluated in the **Grading Recommendations** view.
  - `Slabbed = Yes` → Excluded from grading recommendations and tracked separately in a **Slabbed Portfolio** view valued at each card's existing grade.
- **Future-Ready Architecture:** All ingestion, matching, pricing, and calculation logic lives in `src/pkmn/` so a future dedicated frontend (e.g., FastAPI + React/Next.js) can wrap the exact same library.

---

## 2. Input CSV Schema & Data Hygiene

Matching `src/notebooks/data_loading.ipynb`, ingestion explicitly selects the following **9 required columns** and drops/ignores any extra columns (such as `UG Cost (11/15/26)` since live ungraded pricing comes directly from the API):

```python
REQUIRED_COLUMNS = [
    "No.", "Name", "Set", "Variant", "Language",
    "Quantity", "Slabbed", "Grade", "Condition",
]
```

| CSV Column | Normalized Field | Type | Notes & Cleaning Rules |
| :--- | :--- | :--- | :--- |
| `No.` | `card_number`, `local_number`, `printed_total` | `str`, `str`, `str \| None` | Strip whitespace and trailing `/` (`"15/"` → `"15"`, `"157/"` → `"157"`). Split on `/` into `local_number` (e.g., `"103"`, `"SWSH144"`, `"15"`) and nullable `printed_total` (e.g., `"110"`, or `None` for promos & vintage JP cards without a denominator). |
| `Name` | `name` | `str` | Strip whitespace (`"Mew "`). Extract edition/error cues like `"First Edition"` or `"Incorrect Damage"` into search hints while preserving display name. |
| `Set` | `set_name` | `str` | Strip leading/trailing whitespace (`" Pokemon Obsidian Flames "`). Normalize optional `"Pokemon "` / `"Pokemon Japanese "` prefixes when matching APIs. |
| `Variant` | `variant` | `str` | Strip whitespace (`"Full Art "`). Normalize common variants (`Holofoil`, `Reverse Holo`, `Full Art`, `Common`, `1st Edition`). |
| `Language` | `language` | `enum` | `EN`, `JP` (extensible to other languages). |
| `Quantity` | `quantity` | `int` | Default `1` if blank. Used for total portfolio & batch grading totals. |
| `Slabbed` | `is_slabbed` | `bool` | Parse `"Yes"`/`"No"` (case-insensitive). Splits cards into Slabbed Portfolio vs. Grading Candidates. |
| `Grade` | `existing_grade` | `float \| None` | Supports integer and half grades (e.g., `5.0`, `6.5`, `9.0`, `9.5`) for already-slabbed cards; `None` when `Slabbed = No`. |
| `Condition` | `condition` | `enum` | Single label (`Excellent`, `Good`, `Mid`, `Poor`, `Damaged`, case-insensitive) or slash-separated multi-condition string when `Quantity > 1` (see Section 2.1). |

### 2.1 Multi-Condition Rows (`Quantity > 1`)
When a single CSV row has multiple copies in different conditions, the default expected format is slash-separated per-copy labels matching `Quantity` (e.g., `Mid/Good` for qty 2, `Mid/Good/Good` for qty 3):

| CSV `Quantity` | CSV `Condition` | Normalized Behavior |
| :---: | :--- | :--- |
| `2` | `Excellent` | Stays 1 row: `Excellent` × `2` |
| `2` | `Mid/Good` | Explodes into 2 rows: `Mid` × `1`, `Good` × `1` |
| `3` | `Mid/Good/Good` | Explodes & groups by condition: `Mid` × `1`, `Good` × `2` |
| `3` | `Mid/Good` *(ambiguous)* | **Stops & prompts user** to assign counts per condition (must sum to `Quantity = 3`) before running price lookups |

- **Why explode to flat rows:** Each copy can receive an independent grading verdict (e.g., `Good` → Grade, `Mid` → Keep Raw), Polars/Streamlit stay flat and vectorized, and API calls still deduplicate by card identity (so exploded rows incur **zero extra API calls**).
- **Traceability:** Every normalized row retains `source_row_id` pointing back to its original CSV line.
- **Ambiguity gate:**
  - **Streamlit UI:** Halts analysis and renders a quick inline resolution form for any ambiguous row (`Mid: [ ]`, `Good: [ ]` summing to `Quantity`) before calling the pricing API.
  - **CLI:** Prompts interactively for each ambiguous row's condition counts (or exits with a clear error when `--non-interactive` is passed).

### Observed Edge Cases in Sample Data
- **Japanese & Error Cards:** e.g., `157/ Typhlosion Incorrect Damage` (`JP`), `120/190 Heatran` (`Pokemon Japanese Shiny Star V`).
- **Potential Typos / Mismatches:** e.g., `086/084 Armarouge` lists set `Pokemon Pitch Black`, and `254/264 Greedent V` shares a card number with `254/264 Genesect V`. The card matcher must handle low-confidence matches gracefully and surface them in a **Review Queue** rather than failing the whole upload.

### Polars vs. Pandas
- **Recommendation: Use Polars** for CSV ingestion, strict schema validation, string cleaning, and vectorized profit/ROI calculations.
- *Reality check on performance:* For tens to thousands of cards, network API latency will dominate execution time (~99%+), not DataFrame compute. Polars is still a great choice for its clean expression API, strong typing, memory efficiency, and native Streamlit support (`st.dataframe` renders Polars DataFrames directly).
- *Python 3.14 note:* `pyproject.toml` targets `>=3.14`. During Phase 1 we will verify prebuilt wheels for `polars`, `streamlit`, `pydantic`, and `httpx` on Python 3.14 (and pin/adjust `.python-version` only if any UI dependency lacks 3.14 wheels).

---

## 3. SQLite Relational Data Model (`data/pkmn.db`)

Instead of storing mixed conditions in a single cell or duplicating price lookups across copies, the local SQLite database uses a normalized relational schema with lookup FKs and a separate price history/cache table:

```text
                       ┌──> sets
                       ├──> variants
owners ──< inventory >── cards ──> languages
                         │
                         └──< card_prices (per provider + fetched_at)
```

### Why `No.` Alone Is Not the Primary Key
`No.` is only `<card number>/<set total>` (e.g., `14/82`), not a globally unique card ID:
- Same `No.` & `Set`, different editions/variants/prices: e.g., `14/82 Dark Weezing First Edition` vs. `14/82 Dark Weezing` Unlimited, or `48/165 Gengar` Reverse Holo vs. Holofoil.
- Same `No.` across different sets (multiple sets share `/165`, `/198`, etc.) and across `EN` vs. `JP`.
- Promos and vintage Japanese cards often omit denominators (`15/`, `157/`).

With normalized lookup FKs, `cards` enforces uniqueness natively via `UNIQUE(set_id, card_number, name, variant_id, language_id)`.

### Schema Overview

#### Lookup Tables
1. **`owners`** *(lightweight stub ready to evolve into multi-user `users` later)*
   - `id` `INTEGER PRIMARY KEY` *(defaults to `1` = `"default"` locally)*
   - `name` `TEXT UNIQUE NOT NULL`
   - `created_at` `TEXT NOT NULL`
2. **`sets`** *(maps CSV set names/typos to canonical API sets once per set)*
   - `id` `INTEGER PRIMARY KEY` *(internal auto-incrementing row number, e.g. `1`, `2`, `3` — NOT the `/110` number printed on a card, so `Pokemon Promo` and JP sets always have a valid `id`)*
   - `name` `TEXT UNIQUE NOT NULL` *(cleaned CSV set name, e.g., `"Pokemon Holon Phantoms"`, `"Pokemon Promo"`)*
   - `canonical_name` `TEXT` *(normalized API set name, nullable until matched)*
   - `provider_set_id` `TEXT` *(optional provider set code/ID)*
3. **`variants`** *(eliminates casing/spacing duplicates like `"Full Art "` vs. `"Full Art"`)*
   - `id` `INTEGER PRIMARY KEY`
   - `name` `TEXT UNIQUE NOT NULL` *(e.g., `Holofoil`, `Reverse Holo`, `Full Art`, `Common`)*
4. **`languages`** *(enforces valid language codes & maps to API language parameters)*
   - `id` `INTEGER PRIMARY KEY`
   - `code` `TEXT UNIQUE NOT NULL` *(e.g., `EN`, `JP`, `NL`)*
   - `name` `TEXT NOT NULL` *(e.g., `English`, `Japanese`, `Not Listed`)*
5. **`providers`** *(pricing source registry & daily credit limits)*
   - `id` `INTEGER PRIMARY KEY`
   - `code` `TEXT UNIQUE NOT NULL` *(e.g., `pokemon_price_tracker`, `pricecharting`, `tcgapi`, `manual`, `mock`)*
   - `name` `TEXT NOT NULL`
   - `daily_limit` `INTEGER` *(nullable; e.g., `100` for free-tier PPT)*

#### Core Tables
6. **`cards`** *(pure catalog — 1 row per unique priceable card)*
   - `id` `INTEGER PRIMARY KEY`
   - `set_id` `INTEGER NOT NULL REFERENCES sets(id)`
   - `card_number` `TEXT NOT NULL` *(cleaned full string, e.g., `"103/110"`, `"SWSH144"`, `"15"`, `"157"`)*
   - `local_number` `TEXT NOT NULL` *(part before `/`, e.g., `"103"`, `"SWSH144"`, `"15"` — used for API searches)*
   - `printed_total` `TEXT` *(part after `/`, e.g., `"110"`, `"H32"`, or `NULL` for promos & vintage JP sets)*
   - `name` `TEXT NOT NULL`
   - `variant_id` `INTEGER NOT NULL REFERENCES variants(id)`
   - `language_id` `INTEGER NOT NULL REFERENCES languages(id)`
   - `provider_id` `INTEGER REFERENCES providers(id)` *(nullable until matched)*
   - `provider_card_id` `TEXT`
   - `match_confidence` `REAL` *(0–100)*
   - `match_locked` `INTEGER NOT NULL DEFAULT 0` *(set to `1` when manually confirmed so re-imports never overwrite it)*
   - `UNIQUE(set_id, card_number, name, variant_id, language_id)`

7. **`card_prices`** *(decoupled market quotes — supports swapping providers & future price history)*
   - `id` `INTEGER PRIMARY KEY`
   - `card_id` `INTEGER NOT NULL REFERENCES cards(id)`
   - `provider_id` `INTEGER NOT NULL REFERENCES providers(id)`
   - `ungraded_price` `REAL`
   - `graded_prices_json` `TEXT` *(normalized JSON map: `{"PSA": {"8": 120.0, "9": 210.0, "10": 650.0}, "CGC": {...}}`)*
   - `fetched_at` `TEXT NOT NULL` *(ISO timestamp used for 24h+ TTL freshness checks)*

8. **`inventory`** *(1 row per `(owner_id, card_id, is_slabbed, condition, existing_grade)`)*
   - `id` `INTEGER PRIMARY KEY`
   - `owner_id` `INTEGER NOT NULL REFERENCES owners(id)` *(defaults to `1`)*
   - `card_id` `INTEGER NOT NULL REFERENCES cards(id)`
   - `quantity` `INTEGER NOT NULL`
   - `is_slabbed` `INTEGER NOT NULL` *(0 = ungraded candidate, 1 = already slabbed)*
   - `existing_grade` `REAL` *(nullable; supports half-grades like `6.5`, `9.5`)*
   - `condition` `TEXT NOT NULL CHECK (condition IN ('Excellent', 'Good', 'Mid', 'Poor', 'Damaged'))`
   - `source_sheet` `TEXT` *(uploaded filename / batch tag)*
   - `source_row_id` `INTEGER` *(original CSV line number for traceability)*
   - `updated_at` `TEXT NOT NULL`

*(Plus `api_usage(date TEXT, provider_id INTEGER REFERENCES providers(id), calls_used INTEGER, PRIMARY KEY (date, provider_id))` to track daily free-tier credits.)*

### Read View & Where to Stop Normalizing
- **SQLite View (`v_inventory_latest`):** Joins `inventory → cards → sets / variants / languages / owners` + the latest `card_prices` quote per card/provider so Polars can load the full analysis frame in a single query while all writes remain strictly normalized.
- **Intentionally NOT split further:**
  - `condition` stays a `CHECK`-constrained text enum (fixed 5-label domain tied directly to grading logic).
  - `graded_prices_json` stays JSON inside `card_prices` (avoids 30+ sparse rows per card per snapshot for an MVP).
- **Live Admin-Editable Grading Tiers (`graders` + `grading_tiers`):**
  - `graders(id, code UNIQUE, name, default_shipping_per_card)` and `grading_tiers(id, grader_id FK, name, fee, max_declared_value, min_cards, requires_membership, turnaround_days, enabled, updated_at)` live in SQLite as the runtime source of truth so admins/UI can edit fees without redeploying code.
  - `config/grading_tiers.toml` acts as the initial seed file (`INSERT OR IGNORE` on `db.init_db()`, or `seed_grading_tiers(overwrite=True)` to reset).

### How Polars & SQLite Work Together
- **Ingest:** Polars reads the CSV, validates/normalizes rows, pauses on any ambiguous multi-condition rows, resolves/upserts `sets`, `variants`, `languages`, and unique `cards`, then writes holdings to `inventory`.
- **Price Refresh:** Only `cards` rows without a fresh quote in `card_prices` (newer than TTL for the active provider) hit the pricing API—so duplicate cards and split conditions cost **0 extra API calls**.
- **Analysis:** Polars queries `v_inventory_latest` (or joins `inventory` + latest `card_prices`) to run vectorized Min/Mid/Max profit, tier upcharge, ROI, and recommendation calculations.

---

## 4. Domain Logic & Grading Economics

### 4.1 Self-Grading Condition → Grade Range Mapping

| Self-Grade Label | Expected Grade Range | Min Grade | Mid Grade | Max Grade |
| :--- | :---: | :---: | :---: | :---: |
| **Excellent** | 8 – 10 | 8 | 9 | 10 |
| **Good** | 6 – 8 | 6 | 7 | 8 |
| **Mid** | 4 – 6 | 4 | 5 | 6 |
| **Poor** | 2 – 4 | 2 | 3 | 4 |
| **Damaged** | 1 | 1 | 1 | 1 |

*(Configurable in settings in case you want to tune ranges later.)*

### 4.2 Dynamic Grading Cost Engine (Tiers + Upcharges + Shipping)

Grading companies price submissions by **Max Declared Value** (the card's *post-grading* market value) and charge an **upcharge** if a card grades higher than the submitted tier's cap. Because a card's Min, Mid, and Max outcomes can land in *different* tiers (e.g., an Expedition Dragonite worth $300 at grade 5 vs. $1,200 at grade 8), the fee is computed **per projected grade outcome**.

All fee tables live in an editable `config/grading_tiers.toml` file (and can be overridden in the Streamlit sidebar):

#### Default Reference Tiers (2026 baseline — editable in config)
- **PSA:**
  - Bulk (`≤ $500`, ~$31.99, 15-card min, club membership) — toggleable
  - Value (`≤ $500`, ~$39.99)
  - Standard (`≤ $1,000`, ~$59.99)
  - Priority (`≤ $1,500`, ~$79.99)
  - Express (`≤ $2,500`, ~$149.00)
  - Super Express (`≤ $5,000`, ~$349.00)
  - Walk-Through (`≤ $10,000+`, ~$599.00)
- **CGC:**
  - Bulk (`≤ $500`, $17.00, 25-card min) — toggleable
  - Economy (`≤ $1,000`, $20.00)
  - Standard (`≤ $3,000`, $55.00)
  - Express (`≤ $10,000`, $100.00)
  - WalkThrough (`≤ $100,000`, $300.00)
- **BGS:**
  - Base (`≤ $500`, ~$17.95 w/ subgrades)
  - Standard (`≤ $1,000`, ~$34.95)
  - Express (`≤ $2,500+`, ~$99.95)

Additional configurable per-card cost inputs:
- **Inbound + outbound shipping & insurance** (default e.g. `$5.00/card` amortized across a submission, or flat batch shipping divided by selected cards).
- **Optional Marketplace Selling Fee %** (e.g., eBay ~13.25%, default `0%` / toggleable in UI so you can evaluate pure asset value vs. flip-after-fees profit).

### 4.3 Profit, ROI & Recommendation Rules

For each ungraded card (`Slabbed = No`) and each projected grade $g \in \{\text{min}, \text{mid}, \text{max}\}$:

1. **Projected Graded Value:** $V_g$ (from pricing provider for chosen grader & grade $g$).
2. **Current Ungraded Value:** $V_{\text{raw}}$ (fetched live from the pricing provider).
3. **Applicable Grading Cost:**
   $$\text{Cost}(g) = \text{TierFee}(\text{grader}, V_g) + \text{ShippingPerCard}$$
4. **Optional Selling Fee Delta:** If marketplace fee toggle $r$ (e.g. `0.1325`) is enabled, compare net proceeds after fees on both sides: $V_g(1 - r) - V_{\text{raw}}(1 - r) - \text{Cost}(g)$.
5. **Net Grading Profit (vs. Selling Raw Today):**
   $$\text{NetProfit}(g) = V_g - V_{\text{raw}} - \text{Cost}(g)$$
6. **Grading Spend ROI:**
   $$\text{GradingROI}(g) = \frac{\text{NetProfit}(g)}{\text{Cost}(g)}$$
   *(We will also display **Total Capital ROI** $= \frac{\text{NetProfit}(g)}{V_{\text{raw}} + \text{Cost}(g)}$ so you can compare grading upside relative to the card's value.)*

#### Recommendation Classification (Thresholds Configurable)
- **Strong Grade:** `NetProfit(min) > 0` OR (`NetProfit(mid) >= $25` and `NetProfit(min) >= -$15`) — profitable across most likely outcomes.
- **Grade (Upside / Speculative):** `NetProfit(mid) > 0` or `NetProfit(max) >= $40` while `NetProfit(min) < 0` — worth considering if you are confident in your self-grade (common for modern cards where only a 10 profits).
- **Do Not Grade (Keep Raw):** `NetProfit(max) <= 0` — even the best-case grade loses money after grading fees.
- **Insufficient Data / Needs Review:** Card could not be matched confidently or graded comps are missing for the target grade range.

> **Important Safeguard on Sparse Comps:** Lower grades (1–6) and niche variants often lack recent sales data. Missing grade prices are strictly stored as `None` (`N/A`), **never** coerced to `$0`, so they don't distort profit calculations.

### 4.4 Already-Slabbed Cards (`Slabbed = Yes`)
- Excluded from grading recommendations.
- Valued at their recorded `Grade` (e.g., `5`, `6.5`, `9`, `9.5`). When an API only returns integer grades, half-grades interpolate cleanly between adjacent integer grades (e.g., `9.5` → midpoint of `9` and `10`, clearly badged as estimated).
- Displayed in a dedicated **Slabbed Portfolio** tab showing current estimated slab value, live raw equivalent, slab premium, and total portfolio value.

---

## 5. Pricing Provider Architecture & Swappability

To start free and seamlessly upgrade later (e.g., PriceCharting Legendary, `tcgapi.dev`, TCGPlayer + eBay, or Collectr-style feeds), all pricing goes through a strict provider protocol backed by the SQLite `cards` table:

```text
CSV (Polars)
   │
   ▼
Ingest & Normalize ──► SQLite (`owners`, `inventory`, `cards` w/ TTL cache)
                                    │ (stale / missing price or force refresh)
                                    ▼
                           PriceProvider Protocol
                     ┌──────────────┼──────────────┬──────────────┐
                     ▼              ▼              ▼              ▼
           PokemonPriceTracker  PriceCharting   TCG API       MockProvider
             (Free MVP: 100/d)   (Future paid) (Future paid) (Tests/offline)
```

### Provider Interface (`src/pkmn/providers/base.py`)
Every provider implements two methods:
- `search_card(card: CardRow) -> list[CardMatchCandidate]`
- `get_prices(provider_card_id: str) -> PriceQuote`

Where `PriceQuote` returns a normalized structure:
- `ungraded_market: float | None`
- `graded_prices: dict[Grader, dict[int, float]]` (e.g., `{"PSA": {8: 120.0, 9: 210.0, 10: 650.0}, "CGC": {...}}`)
- `source: str`, `fetched_at: datetime`, `sample_counts: dict` (number of recent sales if available)

### Free-Tier MVP Strategy (`PokemonPriceTracker`)
- **Why start here:** Free tier includes **100 credits/day**, supports both **English and Japanese** Pokémon cards, and includes **eBay graded PSA sales data** (`includeEbay=1`).
- **Protecting your daily quota:**
  1. **Local SQLite Database (`data/pkmn.db`, gitignored):** Persists lookup tables (`owners`, `sets`, `variants`, `languages`), `cards`, `inventory`, and `card_prices` (with 24h+ TTL checks). Tweaking grading fees, switching tiers, or re-uploading the same CSV uses **0 API calls**.
  2. **Natural Deduplication via `cards`:** Because `inventory` references unique rows in `cards` by `(set_id, card_number, name, variant_id, language_id)`, duplicate rows (e.g., 2x `025/025 Mew`) and split multi-condition rows (`Mid/Good`) automatically trigger only **1** API lookup.
  3. **Rate Limiter & Credit Counter:** Track daily requests in `api_usage` and show remaining budget in the Streamlit UI.
- **Note on CGC / BGS on free tier:** Free eBay-derived APIs have strongest coverage for PSA and sparser coverage for CGC/BGS. When CGC/BGS comps are unavailable on the free provider, the UI will clearly display `N/A` (and optionally allow toggling an estimated multiplier vs. PSA or manual price override until a paid multi-grader provider like PriceCharting or `tcgapi.dev` is plugged in).

---

## 6. Proposed Repository Layout

```text
pkmn/
├── PLAN.md                         # This implementation plan
├── pyproject.toml                  # Dependencies & CLI entrypoint (`pkmn`)
├── .env.example                    # Template for API keys (PPT_API_KEY, PRICECHARTING_API_KEY, etc.)
├── config/
│   └── grading_tiers.toml          # Editable PSA / CGC / BGS fee tiers & defaults
├── data/
│   ├── pkmn_slabs_box_sheet.csv    # Sample inventory CSV
│   └── pkmn.db                     # Local SQLite DB (gitignored): lookups + cards, card_prices, inventory
├── src/
│   ├── notebooks/
│   │   └── data_loading.ipynb      # Existing exploration notebook
│   └── pkmn/                       # Core reusable Python package
│       ├── __init__.py
│       ├── models.py               # Pydantic models (CardRow, InventoryItem, PriceQuote, GradingResult, etc.)
│       ├── db.py                   # SQLite schema init, lookup/card/price/inventory upserts, v_inventory_latest view
│       ├── ingest.py               # Polars CSV reader, multi-condition split/ambiguity check, normalization
│       ├── matcher.py              # Card query builder, fuzzy scoring, persistent manual overrides
│       ├── grading.py              # Condition->range map, tier/upcharge calculator, TOML loader
│       ├── analyzer.py             # Reads `v_inventory_latest` into Polars + profit/ROI & recommendation pipeline
│       ├── cli.py                  # CLI: `uv run pkmn analyze data/pkmn_slabs_box_sheet.csv`
│       ├── providers/
│       │   ├── __init__.py
│       │   ├── base.py             # PriceProvider protocol & provider registry
│       │   ├── pokemon_price_tracker.py  # Free-tier MVP implementation
│       │   ├── pricecharting.py    # Future paid provider stub
│       │   ├── tcgapi.py           # Future paid provider stub
│       │   └── mock.py             # Deterministic fixture provider for tests & offline dev
│       └── ui/
│           └── app.py              # Lightweight Streamlit local web app
└── tests/
    ├── test_ingest.py              # Validates cleaning, multi-condition splits & ambiguity handling
    ├── test_db.py                  # SQLite schema, owners/cards/inventory upserts & TTL cache tests
    ├── test_grading.py             # Tier upcharge, Min/Mid/Max profit, ROI & recommendation tests
    ├── test_matcher.py             # Fuzzy match confidence & locked override tests
    └── test_analyzer.py            # End-to-end pipeline test with MockProvider
```

---

## 7. Streamlit Local Web UI Design

Designed for fast local iteration without blocking a future standalone frontend:

### Sidebar Controls
- **CSV Uploader** (drag-and-drop CSV, plus a one-click *"Load sample `pkmn_slabs_box_sheet.csv`"* button).
- **Pricing Provider:** Dropdown (`PokemonPriceTracker (Free)`, `Mock / Offline`, future paid providers), cache TTL toggle, and **Force Refresh** button.
- **Grader Settings:** Choose `PSA`, `CGC`, `BGS`, or `Best Grader Comparison`; toggle membership/bulk tiers; edit per-card shipping/insurance & optional eBay fee %.
- **Recommendation Thresholds:** Adjust minimum Mid-grade profit (`$`) and max acceptable Min-grade downside (`$`).

### Main Views (Tabs)
- **Pre-Analysis Gate (shown only if needed):** If any uploaded row has an ambiguous multi-condition split (e.g., `Quantity = 3` with `Condition = "Mid/Good"`), pause before API lookups and prompt the user to enter how many copies belong to each condition label (validated to sum to `Quantity`).
1. **Grading Recommendations (`Slabbed = No`):**
   - **KPI Strip:** Ungraded cards count, cards recommended to grade, total raw value, estimated total grading cost, projected Mid-grade net profit.
   - **Interactive Table:** Sortable/filterable by recommendation badge, set, language, condition, and profit. Columns: Card, Set, Variant, Condition (Range), Live Raw $, Min/Mid/Max Graded $, Applied Tier Fee $, Min/Mid/Max Net Profit $, ROI %, Verdict.
   - **Row Inspector:** Select any card to see exact grade-by-grade price breakdown (e.g., PSA 8 / 9 / 10), matched API card details, and PSA vs. CGC comparison.
   - **Export:** Download enriched results as CSV.
2. **Slabbed Portfolio (`Slabbed = Yes`):**
   - Table of already-graded cards with recorded `Grade`, live estimated slab value, live ungraded value, and portfolio totals.
3. **Match Review & Overrides:**
   - Lists any low-confidence or unmatched cards (e.g., `Pokemon Pitch Black` or duplicate numbers).
   - Lets you search/select the right API card match or enter manual prices; saves the mapping to SQLite so future CSV uploads match automatically.

---

## 8. Phased Implementation Roadmap (Checklist)

### Phase 1 — Package Setup, SQLite Schema & Polars CSV Ingestion
- [x] Restructure `src/__init__.py` → `src/pkmn/` and update `pyproject.toml` dependencies (`polars`, `pydantic`, `httpx`, `streamlit`, `rapidfuzz`, `python-dotenv`, `pytest`).
- [x] Verify prebuilt Python 3.14 wheels for all dependencies.
- [x] Add `*.db` and `.env` to `.gitignore` and create `.env.example`.
- [x] Implement `models.py` and `db.py` (SQLite schema for `owners`, `sets`, `variants`, `languages`, `cards`, `card_prices`, `inventory`, `api_usage`, and the `v_inventory_latest` view; seed default `owner_id = 1` and `EN`/`JP` languages).
- [x] Implement `ingest.py` with Polars to parse and clean `data/pkmn_slabs_box_sheet.csv` (9 required columns, `local_number` + nullable `printed_total`), explode/group slash-separated multi-condition rows (`Mid/Good/Good`), detect ambiguous condition counts for user resolution, and upsert normalized records into SQLite.
- [x] Write `tests/test_ingest.py` and `tests/test_db.py` verifying all 32 sample rows parse cleanly, deduplicate unique `cards`, handle multi-condition splits & ambiguities, and round-trip cleanly through SQLite.

### Phase 2 — Grading Economics Engine & DB-Backed Tiers
- [x] Create `config/grading_tiers.toml` seed file with PSA, CGC, and BGS declared-value tiers, shipping defaults, and recommendation thresholds.
- [x] Add `graders` and `grading_tiers` tables + admin CRUD (`seed_grading_tiers`, `list_graders`, `get_grading_tiers`, `upsert_grading_tier`, `update_grader_shipping`) to `src/pkmn/db.py` (seeded automatically on `init_db()` while preserving admin edits).
- [x] Implement `grading.py` (condition-to-range mapping, dynamic tier + upcharge selection, shipping/marketplace fee calculation, Min/Mid/Max profit & ROI, recommendation classifier, slab half-grade valuation, and multi-grader comparison).
- [x] Write comprehensive unit tests in `tests/test_grading.py` and `tests/test_db.py` covering tier upcharge boundaries ($499 vs. $501), membership/bulk toggles, damaged/low-value/sparse-comp cards, marketplace fees, slab half-grade interpolation, and DB tier persistence/reset.

### Phase 3 — Pricing Providers & Card Matching
- [x] Implement `providers/base.py` and `providers/mock.py` (offline fixture provider).
- [x] Implement `providers/pokemon_price_tracker.py` (async `httpx` client with rate limiting, retries, EN/JP support, and `includeEbay=true` parsing) plus stub files for `pricecharting.py` and `tcgapi.py`.
- [x] Implement `matcher.py` using `rapidfuzz` on normalized `local_number`, `name`, `set`, `variant`, and `language`, outputting a confidence score (`0–100`) and respecting `match_locked` manual overrides in `cards`.
- [x] Write `tests/test_matcher.py` verifying match confidence and TTL refresh behavior.

### Phase 4 — Analysis Pipeline, CLI & Streamlit UI
- [x] Implement `analyzer.py` loading `v_inventory_latest` into Polars and running grading calculations into clean ungraded/slabbed output DataFrames.
- [x] Implement `cli.py` (`uv run pkmn analyze data/pkmn_slabs_box_sheet.csv --grader psa --out report.csv`).
- [x] Build `src/pkmn/ui/app.py` (Streamlit 3-tab UI with pre-analysis ambiguity gate, sidebar controls, KPI cards, interactive tables, match review overrides, and CSV download).
- [x] End-to-end verification on `data/pkmn_slabs_box_sheet.csv` using `MockProvider` (plus CLI & live `PokemonPriceTracker` readiness once `PPT_API_KEY` is added to `.env`).

### Phase 5 — Future Enhancements (Post-MVP)
- [ ] Plug in paid provider (`PriceCharting` or `tcgapi.dev`) for richer CGC/BGS and historical sales data.
- [ ] Evolve `owners` into authenticated multi-user accounts (`users`) behind a FastAPI backend + custom web frontend.
- [ ] Add batch submission optimizer (e.g., grouping 15+ PSA Bulk or 25+ CGC Bulk candidates to unlock bulk tier minimums).
- [ ] Track historical price snapshots over time to see how portfolio/grading ROI shifts.

---

## 9. Key Risks & Mitigations

| Risk | Mitigation |
| :--- | :--- |
| **Free API daily limit (100 credits/day)** | SQLite caching (24h+ TTL), batch/deduplicate repeated cards (e.g., 2x `Mew`), and show remaining daily quota before fetching. |
| **Dirty/ambiguous card entries in CSV** | Automated normalization + `rapidfuzz` confidence scoring + persistent manual match overrides in SQLite so each tricky card is fixed once. |
| **Sparse graded sales for low grades (1–6) or CGC/BGS** | Represent missing comps explicitly as `N/A` (never `$0`), surface sample counts where available, and allow manual price overrides. |
| **Grading fee changes over time** | Externalize all fee schedules to `config/grading_tiers.toml` + editable UI controls. |
| **Python 3.14 wheel availability** | Verify `polars` and `streamlit` wheels upfront during Phase 1 before writing code. |
