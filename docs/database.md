# Database Architecture & Schema (`data/pkmn.db`)

The local SQLite database lives at `data/pkmn.db` (gitignored) and is managed by [`src/pkmn/db.py`](../src/pkmn/db.py). Foreign key enforcement (`PRAGMA foreign_keys = ON`) is enabled on every connection.

---

## 1. Entity-Relationship Diagram

```mermaid
erDiagram
    OWNERS ||--o{ INVENTORY : owns
    SETS ||--o{ CARDS : contains
    VARIANTS ||--o{ CARDS : classifies
    LANGUAGES ||--o{ CARDS : prints_in
    PROVIDERS ||--o{ CARDS : matched_via
    PROVIDERS ||--o{ CARD_PRICES : quotes
    PROVIDERS ||--o{ API_USAGE : tracks
    GRADERS ||--o{ GRADING_TIERS : offers
    CARDS ||--o{ INVENTORY : held_as
    CARDS ||--o{ CARD_PRICES : valued_by

    OWNERS {
        INTEGER id PK
        TEXT name UK
        TEXT created_at
    }

    SETS {
        INTEGER id PK
        TEXT name UK
        TEXT canonical_name
        TEXT provider_set_id
    }

    VARIANTS {
        INTEGER id PK
        TEXT name UK
    }

    LANGUAGES {
        INTEGER id PK
        TEXT code UK
        TEXT name
    }

    PROVIDERS {
        INTEGER id PK
        TEXT code UK
        TEXT name
        INTEGER daily_limit
    }

    GRADERS {
        INTEGER id PK
        TEXT code UK
        TEXT name
        REAL default_shipping_per_card
    }

    GRADING_TIERS {
        INTEGER id PK
        INTEGER grader_id FK
        TEXT name
        REAL fee
        REAL fee_pct_fmv
        REAL max_declared_value
        INTEGER min_cards
        INTEGER requires_membership
        TEXT turnaround_days
        INTEGER is_jumbo
        INTEGER enabled
        TEXT updated_at
    }

    CARDS {
        INTEGER id PK
        INTEGER set_id FK
        TEXT card_number
        TEXT local_number
        TEXT printed_total
        TEXT name
        INTEGER variant_id FK
        INTEGER language_id FK
        INTEGER provider_id FK
        TEXT provider_card_id
        REAL match_confidence
        INTEGER match_locked
    }

    CARD_PRICES {
        INTEGER id PK
        INTEGER card_id FK
        INTEGER provider_id FK
        REAL ungraded_price
        TEXT graded_prices_json
        TEXT fetched_at
    }

    INVENTORY {
        INTEGER id PK
        INTEGER owner_id FK
        INTEGER card_id FK
        INTEGER quantity
        INTEGER is_slabbed
        REAL existing_grade
        TEXT condition
        TEXT source_sheet
        INTEGER source_row_id
        TEXT updated_at
    }

    API_USAGE {
        TEXT date PK
        INTEGER provider_id PK
        INTEGER calls_used
    }
```

---

## 2. Design Rationale

- **6 Lookup / Reference Tables (`owners`, `sets`, `variants`, `languages`, `providers`, `graders`) + Admin-Editable `grading_tiers`:**
  - `owners` starts with a single seeded default owner (`id = 1`, `name = 'default'`) so the schema can evolve cleanly into multi-user accounts later.
  - `sets` maps messy CSV set names (e.g., `"Pokemon Holon Phantoms"`, `"Pokemon Promo"`, or typos like `"Pokemon Pitch Black"`) to canonical API sets **once per set** instead of per card.
  - `variants` and `languages` guarantee consistent naming (`"Full Art"` vs. `"Full Art "`, `"JP"` → `"Japanese"`) via foreign keys.
  - `providers` centralizes pricing source metadata (`code`, display `name`, and `daily_limit`) referenced via `provider_id` FK across `cards`, `card_prices`, and `api_usage`.
  - `graders` and `grading_tiers` are seeded on first run from [`config/grading_tiers.toml`](../config/grading_tiers.toml), then treated as the **live source of truth** in SQLite so admins/UI can update PSA/CGC/BGS fees, declared-value caps, or disable paused tiers without redeploying code.
- **Pure Catalog (`cards`) vs. Holdings (`inventory`):**
  - A unique Pokémon card exists **once** in `cards`, enforced by `UNIQUE(set_id, card_number, name, variant_id, language_id)`.
  - Multiple copies in different conditions (`Mid` vs. `Good`) or different slab grades (`Mew` Grade `9.0` vs. `9.5`) live as separate rows in `inventory` pointing to the **same `card_id`**—so API lookups are naturally deduplicated.
  - `sets.id` is an internal auto-incrementing SQLite key, completely separate from the printed `/110` total on a card. Promos (`SWSH144`, `15/`) and vintage JP cards (`157/`) simply store `printed_total = NULL`.
- **Decoupled Market Quotes (`card_prices`):**
  - Separating prices from `cards` lets you start on a free API (`pokemon_price_tracker`), switch to a paid API (`pricecharting`, `tcgapi`) later without overwriting old data, enforce TTL caching via `fetched_at`, and keep historical snapshots automatically.

---

## 3. Table Reference

### Lookup Tables

#### `owners`
Seeded on `init_db()` with `(id=1, name='default')`.

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Unique owner ID (defaults to `1` locally). |
| `name` | `TEXT` | `UNIQUE NOT NULL` | Owner display name (future `users` table). |
| `created_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 creation timestamp. |

#### `sets`
| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Surrogate set ID (internal FK; works for promos & JP sets). |
| `name` | `TEXT` | `UNIQUE NOT NULL` | Cleaned CSV set name (e.g., `"Pokemon Expedition"`, `"Pokemon Promo"`). |
| `canonical_name` | `TEXT` | Nullable | Canonical API set name once matched. |
| `provider_set_id` | `TEXT` | Nullable | External set identifier from the pricing provider. |

#### `variants`
| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Surrogate variant ID. |
| `name` | `TEXT` | `UNIQUE NOT NULL` | Normalized finish/variant (e.g., `"Holofoil"`, `"Reverse Holo"`, `"Full Art"`, `"Common"`). |

#### `languages`
Seeded on `init_db()` with `EN` (`English`), `JP` (`Japanese`), `KR`, `ZH`, `FR`, `DE`, `ES`, `IT`, `NL` (`Not Listed`).

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Surrogate language ID. |
| `code` | `TEXT` | `UNIQUE NOT NULL` | Uppercase 2-letter language code (e.g., `"EN"`, `"JP"`, `"NL"`). |
| `name` | `TEXT` | `NOT NULL` | Full language name used in API queries (e.g., `"English"`, `"Japanese"`). |

#### `providers`
Seeded on `init_db()` with `pokemon_price_tracker` (`daily_limit=100`), `pricecharting`, `tcgapi`, `manual`, and `mock`.

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Surrogate provider ID referenced by `cards`, `card_prices`, and `api_usage`. |
| `code` | `TEXT` | `UNIQUE NOT NULL` | Lowercase provider slug (e.g., `"pokemon_price_tracker"`, `"pricecharting"`). |
| `name` | `TEXT` | `NOT NULL` | Human-readable display name (e.g., `"PokemonPriceTracker"`). |
| `daily_limit` | `INTEGER` | Nullable | Daily request/credit quota (`100` for free-tier PPT; `NULL` when unlimited). |

#### `graders`
Seeded on `init_db()` from [`config/grading_tiers.toml`](../config/grading_tiers.toml) (`PSA`, `CGC`, `BGS`).

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Surrogate grader ID referenced by `grading_tiers`. |
| `code` | `TEXT` | `UNIQUE NOT NULL` | Uppercase grader code (e.g., `"PSA"`, `"CGC"`, `"BGS"`, `"TAG"`). |
| `name` | `TEXT` | `NOT NULL` | Display name (e.g., `"PSA (Professional Sports Authenticator)"`). |
| `default_shipping_per_card` | `REAL` | `NOT NULL DEFAULT 5.0 CHECK (>= 0)` | Default amortized inbound/outbound shipping & insurance cost per card. |

#### `grading_tiers`
Live, admin-editable grading company fee schedules (seeded from [`config/grading_tiers.toml`](../config/grading_tiers.toml)).

- **Composite Uniqueness Constraint:** `UNIQUE(grader_id, name)`
- **Index:** `idx_grading_tiers_grader ON grading_tiers (grader_id, enabled, fee)`

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Tier ID. |
| `grader_id` | `INTEGER` | `NOT NULL REFERENCES graders(id) ON DELETE CASCADE` | FK to `graders`. |
| `name` | `TEXT` | `NOT NULL` | Service tier name (e.g., `"Bulk"`, `"Value"`, `"Standard"`, `"Express"`). |
| `fee` | `REAL` | `NOT NULL CHECK (fee >= 0)` | Base per-card grading fee in USD. |
| `fee_pct_fmv` | `REAL` | `NOT NULL DEFAULT 0.0 CHECK (>= 0 AND < 1)` | Optional percentage-of-FMV surcharge (e.g., `0.01` for CGC Unlimited Value: `$300 + 1% FMV`). |
| `max_declared_value` | `REAL` | `CHECK (IS NULL OR > 0)` | Max post-grading declared value covered before an upcharge; `NULL` for uncapped tiers (e.g., BGS or PSA Premium 10). |
| `min_cards` | `INTEGER` | `NOT NULL DEFAULT 1 CHECK (>= 1)` | Minimum card submission count (e.g., `15` for PSA Bulk, `25` for CGC Bulk). |
| `requires_membership` | `INTEGER` | `NOT NULL DEFAULT 0 CHECK (IN (0, 1))` | `1` if paid club membership is required (e.g., PSA Collectors Club). |
| `turnaround_days` | `TEXT` | Nullable | Informational turnaround estimate (e.g., `"75-85 business days"`). |
| `is_jumbo` | `INTEGER` | `NOT NULL DEFAULT 0 CHECK (IN (0, 1))` | `1` for jumbo/oversized specialty tiers (e.g., CGC Jumbo Card) so standard cards never match them. |
| `enabled` | `INTEGER` | `NOT NULL DEFAULT 1 CHECK (IN (0, 1))` | `0` to temporarily pause/hide a tier (e.g., when a grader suspends Economy/Base). |
| `updated_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 timestamp of last seed or admin update. |

---

### Core Tables

#### `cards`
One row per unique priceable card.

- **Composite Uniqueness Constraint:** `UNIQUE(set_id, card_number, name, variant_id, language_id)`

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Unique card ID referenced by `inventory` and `card_prices`. |
| `set_id` | `INTEGER` | `NOT NULL REFERENCES sets(id)` | FK to `sets`. |
| `card_number` | `TEXT` | `NOT NULL` | Cleaned full number string (e.g., `"103/110"`, `"H7/H32"`, `"15"`, `"SWSH144"`). |
| `local_number` | `TEXT` | `NOT NULL` | Card number before `/` (e.g., `"103"`, `"H7"`, `"15"`, `"SWSH144"`). Used for API search. |
| `printed_total` | `TEXT` | Nullable | Printed denominator after `/` (e.g., `"110"`, `"H32"`), or `NULL` for promos & vintage JP cards. |
| `name` | `TEXT` | `NOT NULL` | Cleaned card name (e.g., `"Mewtwo Gold Star"`, `"Dark Weezing First Edition"`). |
| `variant_id` | `INTEGER` | `NOT NULL REFERENCES variants(id)` | FK to `variants`. |
| `language_id` | `INTEGER` | `NOT NULL REFERENCES languages(id)` | FK to `languages`. |
| `provider_id` | `INTEGER` | `REFERENCES providers(id)` (Nullable) | FK to `providers` for the matched catalog source. |
| `provider_card_id` | `TEXT` | Nullable | Provider's canonical card identifier. |
| `match_confidence` | `REAL` | Nullable | Fuzzy match confidence score (`0.0` – `100.0`). |
| `match_locked` | `INTEGER` | `NOT NULL DEFAULT 0 CHECK (IN (0, 1))` | `1` when manually verified by the user; blocks automatic overwrites. |

#### `card_prices`
Append-only market price snapshots per card and provider.

- **Index:** `idx_card_prices_lookup ON card_prices (card_id, provider_id, fetched_at DESC, id DESC)`

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Snapshot ID. |
| `card_id` | `INTEGER` | `NOT NULL REFERENCES cards(id) ON DELETE CASCADE` | FK to `cards`. |
| `provider_id` | `INTEGER` | `NOT NULL REFERENCES providers(id)` | FK to `providers`. |
| `ungraded_price` | `REAL` | Nullable | Live ungraded/raw market price in USD. |
| `graded_prices_json` | `TEXT` | `NOT NULL DEFAULT '{}'` | JSON map by grader & grade, e.g., `{"PSA": {"8": 120.0, "9": 210.0, "10": 650.0}}`. |
| `fetched_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 timestamp used for TTL freshness checks. |

#### `inventory`
One row per holding group (`owner` + `card` + `condition` / `slab grade`).

- **Index:** `idx_inventory_owner_sheet ON inventory (owner_id, source_sheet)`

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | `PRIMARY KEY AUTOINCREMENT` | Holding ID. |
| `owner_id` | `INTEGER` | `NOT NULL REFERENCES owners(id) ON DELETE CASCADE` | FK to `owners`. |
| `card_id` | `INTEGER` | `NOT NULL REFERENCES cards(id) ON DELETE CASCADE` | FK to `cards`. |
| `quantity` | `INTEGER` | `NOT NULL CHECK (quantity >= 1)` | Number of copies in this exact condition/grade. |
| `is_slabbed` | `INTEGER` | `NOT NULL CHECK (is_slabbed IN (0, 1))` | `0` = ungraded grading candidate, `1` = already slabbed. |
| `existing_grade` | `REAL` | Nullable | Recorded slab grade (supports half-grades like `6.5`, `9.5`); `NULL` when ungraded. |
| `condition` | `TEXT` | `NOT NULL CHECK (IN ('Excellent','Good','Mid','Poor','Damaged'))` | Single normalized self-grade condition label. |
| `source_sheet` | `TEXT` | Nullable | Source CSV filename/batch tag for idempotent sheet replacement. |
| `source_row_id` | `INTEGER` | Nullable | 1-based data row index from the source CSV for traceability. |
| `updated_at` | `TEXT` | `NOT NULL` | UTC ISO-8601 sync timestamp. |

#### `api_usage`
Tracks daily API credit usage per provider to stay within free-tier quotas (e.g., 100/day).

| Column | Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `date` | `TEXT` | `PRIMARY KEY` (composite) | UTC date (`YYYY-MM-DD`). |
| `provider_id` | `INTEGER` | `PRIMARY KEY` (composite), `REFERENCES providers(id)` | FK to `providers`. |
| `calls_used` | `INTEGER` | `NOT NULL DEFAULT 0` | Cumulative API calls made on that date. |

---

## 4. Read View: `v_inventory_latest`

To keep writes strictly normalized while giving Polars a single flat table to read, `v_inventory_latest` joins:

```text
inventory
  ├── JOIN owners    ON owners.id = inventory.owner_id
  ├── JOIN cards     ON cards.id = inventory.card_id
  ├── JOIN sets      ON sets.id = cards.set_id
  ├── JOIN variants  ON variants.id = cards.variant_id
  ├── JOIN languages ON languages.id = cards.language_id
  ├── LEFT JOIN providers (matched_provider) ON providers.id = cards.provider_id
  └── LEFT JOIN (latest card_prices per card_id via ROW_NUMBER())
        └── LEFT JOIN providers (price_provider) ON providers.id = card_prices.provider_id
```

### Columns Exposed
`inventory_id`, `owner_id`, `owner_name`, `card_id`, `card_number`, `local_number`, `printed_total`, `name`, `set_id`, `set_name`, `canonical_set_name`, `variant_id`, `variant`, `language_id`, `language_code`, `language_name`, `quantity`, `is_slabbed`, `existing_grade`, `condition`, `source_sheet`, `source_row_id`, `updated_at`, `matched_provider_id`, `matched_provider`, `provider_card_id`, `match_confidence`, `match_locked`, `price_provider_id`, `price_provider`, `ungraded_price`, `graded_prices_json`, `price_fetched_at`.

---

## 5. Concrete Data Example

How 3 real/example CSV rows map into the database:

1. **`025/025 Mew` (two already-slabbed copies: Grade `9` and Grade `9.5`)**
   - `cards`: **1 row** (`set_id` → `Pokemon Celebrations`, `card_number='025/025'`, `local_number='025'`, `printed_total='025'`)
   - `inventory`: **2 rows** pointing to that same `card_id` (`is_slabbed=1, existing_grade=9.0` and `is_slabbed=1, existing_grade=9.5`)
2. **`15/ Cool Porygon` (`Pokemon Promo`, ungraded)**
   - `sets`: `name='Pokemon Promo'` gets its own normal auto-increment `id`
   - `cards`: `card_number='15'`, `local_number='15'`, `printed_total=NULL`
   - `inventory`: `quantity=1, is_slabbed=0, condition='Excellent'`
3. **`48/165 Gengar` (`Quantity=3`, `Condition='Mid/Good/Good'`)**
   - `cards`: **1 row** (`card_number='48/165'`)
   - `inventory`: **2 rows** pointing to that same `card_id` (`condition='Mid', quantity=1` and `condition='Good', quantity=2`)

---

## 6. Common Python Usage

```python
from pkmn.db import Database
from pkmn.ingest import ingest_csv_to_db
from pkmn.models import PriceQuote

db = Database("data/pkmn.db")
db.init_db()

# 1. Ingest a CSV into normalized SQLite tables (idempotent per source_sheet)
result, stats = ingest_csv_to_db("data/pkmn_slabs_box_sheet.csv", db)
print(stats)  # {'unique_cards': 31, 'inventory_rows': 32}

# 2. Load the joined view directly into Polars
df = db.load_inventory_df(owner_id=1)

# 3. Cache a price quote & read it back with a 24h TTL
card_id = int(df["card_id"][0])
db.save_price_quote(
    card_id,
    PriceQuote(
        provider="pokemon_price_tracker",
        ungraded_price=6000.0,
        graded_prices={"PSA": {"5": 7200.0}},
    ),
)
fresh_quote = db.get_latest_price(card_id, provider="pokemon_price_tracker", ttl_hours=24)

# 4. Read or update live grading tiers in SQLite (admin / UI edits persist across restarts)
from pkmn.models import GradingTier

psa_tiers = db.get_grading_tiers("PSA")
db.upsert_grading_tier(
    GradingTier(grader="PSA", name="Value", fee=29.99, max_declared_value=500.0)
)
# Reset back to config/grading_tiers.toml defaults anytime:
# db.seed_grading_tiers(overwrite=True)
```
