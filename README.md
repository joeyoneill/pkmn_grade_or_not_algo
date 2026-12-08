# pkmn — Pokémon Card Grading Profitability Analyzer

Python library, CLI, and local Streamlit app for analyzing self-graded Pokémon card inventories against live ungraded & graded (PSA, CGC, BGS) market prices to calculate grading ROI and submission recommendations.

## Documentation
- **[Implementation Plan & Checklist](./PLAN.md)** — Roadmap, grading economics, and phase tracker.
- **[Database Architecture & Schema](./docs/database.md)** — ER diagram, SQLite table definitions, `v_inventory_latest` view, and usage examples.
- **[CSV Ingestion & Normalization](./docs/ingestion.md)** — Required columns, `No.` parsing, and multi-condition ambiguity handling.
- **[Pricing Providers & Card Matching](./docs/pricing_and_matching.md)** — Swappable provider protocol, PokemonPriceTracker v2 integration, `rapidfuzz` scoring, and TTL caching.

## Quickstart

```bash
# Install dependencies (Python 3.14+ via uv)
uv sync

# Run unit & end-to-end tests
uv run pytest -v

# Analyze your CSV in the terminal (offline mock demo or live PokemonPriceTracker)
uv run pkmn analyze data/pkmn_slabs_box_sheet.csv --grader PSA --provider mock
# uv run pkmn analyze data/pkmn_slabs_box_sheet.csv --grader PSA --provider pokemon_price_tracker --out report.csv

# Launch the local 3-tab Streamlit web app
uv run pkmn ui

# Reset SQLite grading tiers from config/grading_tiers.toml if needed
uv run pkmn sync-tiers --overwrite
```

Copy `.env.example` to `.env` and add `PPT_API_KEY` to test live against the free-tier PokemonPriceTracker API (100 credits/day).
