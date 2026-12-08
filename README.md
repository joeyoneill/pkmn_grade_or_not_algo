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

# Run unit tests
uv run pytest -v
```

Copy `.env.example` to `.env` to configure pricing provider API keys when ready.
