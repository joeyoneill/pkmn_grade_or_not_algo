"""SQLite persistence layer for owners, lookup tables, cards, prices, and inventory."""

import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import polars as pl

from pkmn.grading import load_seed_grading_config
from pkmn.models import (
    CardCatalogRecord,
    GraderInfo,
    GradingTier,
    NormalizedInventoryRow,
    PriceQuote,
)

DEFAULT_DB_PATH = Path("data/pkmn.db")

DEFAULT_LANGUAGES: tuple[tuple[str, str], ...] = (
    ("EN", "English"),
    ("JP", "Japanese"),
    ("KR", "Korean"),
    ("ZH", "Chinese"),
    ("FR", "French"),
    ("DE", "German"),
    ("ES", "Spanish"),
    ("IT", "Italian"),
    ("NL", "Not Listed"),
)

DEFAULT_PROVIDERS: tuple[tuple[str, str, int | None], ...] = (
    ("pokemon_price_tracker", "PokemonPriceTracker", 100),
    ("pricecharting", "PriceCharting", None),
    ("tcgapi", "TCG API", None),
    ("manual", "Manual Override", None),
    ("mock", "Mock Provider", None),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS owners (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    canonical_name TEXT,
    provider_set_id TEXT
);

CREATE TABLE IF NOT EXISTS variants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS languages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    daily_limit INTEGER
);

CREATE TABLE IF NOT EXISTS graders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    default_shipping_per_card REAL NOT NULL DEFAULT 5.0 CHECK (default_shipping_per_card >= 0)
);

CREATE TABLE IF NOT EXISTS grading_tiers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    grader_id INTEGER NOT NULL REFERENCES graders(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    fee REAL NOT NULL CHECK (fee >= 0),
    fee_pct_fmv REAL NOT NULL DEFAULT 0.0 CHECK (fee_pct_fmv >= 0 AND fee_pct_fmv < 1),
    max_declared_value REAL CHECK (max_declared_value IS NULL OR max_declared_value > 0),
    min_cards INTEGER NOT NULL DEFAULT 1 CHECK (min_cards >= 1),
    requires_membership INTEGER NOT NULL DEFAULT 0 CHECK (requires_membership IN (0, 1)),
    turnaround_days TEXT,
    is_jumbo INTEGER NOT NULL DEFAULT 0 CHECK (is_jumbo IN (0, 1)),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL,
    UNIQUE(grader_id, name)
);

CREATE INDEX IF NOT EXISTS idx_grading_tiers_grader
    ON grading_tiers (grader_id, enabled, fee);

CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id INTEGER NOT NULL REFERENCES sets(id),
    card_number TEXT NOT NULL,
    local_number TEXT NOT NULL,
    printed_total TEXT,
    name TEXT NOT NULL,
    variant_id INTEGER NOT NULL REFERENCES variants(id),
    language_id INTEGER NOT NULL REFERENCES languages(id),
    provider_id INTEGER REFERENCES providers(id),
    provider_card_id TEXT,
    match_confidence REAL,
    match_locked INTEGER NOT NULL DEFAULT 0 CHECK (match_locked IN (0, 1)),
    UNIQUE(set_id, card_number, name, variant_id, language_id)
);

CREATE TABLE IF NOT EXISTS card_prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    provider_id INTEGER NOT NULL REFERENCES providers(id),
    ungraded_price REAL,
    graded_prices_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_card_prices_lookup
    ON card_prices (card_id, provider_id, fetched_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS inventory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES owners(id) ON DELETE CASCADE,
    card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    quantity INTEGER NOT NULL CHECK (quantity >= 1),
    is_slabbed INTEGER NOT NULL CHECK (is_slabbed IN (0, 1)),
    existing_grade REAL,
    condition TEXT NOT NULL CHECK (condition IN ('Excellent', 'Good', 'Mid', 'Poor', 'Damaged')),
    source_sheet TEXT,
    source_row_id INTEGER,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inventory_owner_sheet
    ON inventory (owner_id, source_sheet);

CREATE TABLE IF NOT EXISTS api_usage (
    date TEXT NOT NULL,
    provider_id INTEGER NOT NULL REFERENCES providers(id),
    calls_used INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, provider_id)
);

CREATE VIEW IF NOT EXISTS v_inventory_latest AS
WITH ranked_prices AS (
    SELECT
        card_id,
        provider_id,
        ungraded_price,
        graded_prices_json,
        fetched_at,
        ROW_NUMBER() OVER (
            PARTITION BY card_id
            ORDER BY fetched_at DESC, id DESC
        ) AS rn
    FROM card_prices
)
SELECT
    i.id AS inventory_id,
    i.owner_id,
    o.name AS owner_name,
    c.id AS card_id,
    c.card_number,
    c.local_number,
    c.printed_total,
    c.name,
    s.id AS set_id,
    s.name AS set_name,
    s.canonical_name AS canonical_set_name,
    v.id AS variant_id,
    v.name AS variant,
    l.id AS language_id,
    l.code AS language_code,
    l.name AS language_name,
    i.quantity,
    i.is_slabbed,
    i.existing_grade,
    i.condition,
    i.source_sheet,
    i.source_row_id,
    i.updated_at,
    c.provider_id AS matched_provider_id,
    mp.code AS matched_provider,
    c.provider_card_id,
    c.match_confidence,
    c.match_locked,
    rp.provider_id AS price_provider_id,
    pp.code AS price_provider,
    rp.ungraded_price,
    rp.graded_prices_json,
    rp.fetched_at AS price_fetched_at
FROM inventory i
JOIN owners o ON o.id = i.owner_id
JOIN cards c ON c.id = i.card_id
JOIN sets s ON s.id = c.set_id
JOIN variants v ON v.id = c.variant_id
JOIN languages l ON l.id = c.language_id
LEFT JOIN providers mp ON mp.id = c.provider_id
LEFT JOIN ranked_prices rp ON rp.card_id = c.id AND rp.rn = 1
LEFT JOIN providers pp ON pp.id = rp.provider_id;
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Thin wrapper around the local SQLite database."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection]:
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self, *, tiers_seed_path: Path | str | None = None) -> None:
        """Create tables/views and seed default owner, languages, providers, and grading tiers."""
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO owners (id, name, created_at) VALUES (1, 'default', ?)",
                (_utc_now_iso(),),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO languages (code, name) VALUES (?, ?)",
                DEFAULT_LANGUAGES,
            )
            conn.executemany(
                "INSERT OR IGNORE INTO providers (code, name, daily_limit) VALUES (?, ?, ?)",
                DEFAULT_PROVIDERS,
            )
        self.seed_grading_tiers(tiers_seed_path, overwrite=False)

    def _get_or_create_grader(
        self,
        conn: sqlite3.Connection,
        code: str,
        *,
        name: str | None = None,
        default_shipping_per_card: float = 5.0,
    ) -> int:
        upper = code.strip().upper()
        conn.execute(
            """
            INSERT OR IGNORE INTO graders (code, name, default_shipping_per_card)
            VALUES (?, ?, ?)
            """,
            (upper, name or upper, default_shipping_per_card),
        )
        row = conn.execute("SELECT id FROM graders WHERE code = ?", (upper,)).fetchone()
        assert row is not None
        return int(row["id"])

    def seed_grading_tiers(
        self,
        toml_path: Path | str | None = None,
        *,
        overwrite: bool = False,
    ) -> int:
        """Seed ``graders`` and ``grading_tiers`` from ``config/grading_tiers.toml``.

        When ``overwrite=False`` (default), existing admin edits in SQLite are preserved.
        When ``overwrite=True``, grader metadata and tiers are updated to match the TOML file.
        """
        seed = load_seed_grading_config(toml_path)
        now = _utc_now_iso()
        written = 0

        with self.connect() as conn:
            for grader in seed.graders:
                if overwrite:
                    conn.execute(
                        """
                        INSERT INTO graders (code, name, default_shipping_per_card)
                        VALUES (?, ?, ?)
                        ON CONFLICT(code) DO UPDATE SET
                            name = excluded.name,
                            default_shipping_per_card = excluded.default_shipping_per_card
                        """,
                        (grader.code, grader.name, grader.default_shipping_per_card),
                    )
                else:
                    self._get_or_create_grader(
                        conn,
                        grader.code,
                        name=grader.name,
                        default_shipping_per_card=grader.default_shipping_per_card,
                    )

            for tier in seed.tiers:
                grader_id = self._get_or_create_grader(conn, tier.grader)
                if overwrite:
                    conn.execute(
                        """
                        INSERT INTO grading_tiers (
                            grader_id, name, fee, fee_pct_fmv, max_declared_value, min_cards,
                            requires_membership, turnaround_days, is_jumbo, enabled, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(grader_id, name) DO UPDATE SET
                            fee = excluded.fee,
                            fee_pct_fmv = excluded.fee_pct_fmv,
                            max_declared_value = excluded.max_declared_value,
                            min_cards = excluded.min_cards,
                            requires_membership = excluded.requires_membership,
                            turnaround_days = excluded.turnaround_days,
                            is_jumbo = excluded.is_jumbo,
                            enabled = excluded.enabled,
                            updated_at = excluded.updated_at
                        """,
                        (
                            grader_id,
                            tier.name,
                            tier.fee,
                            tier.fee_pct_fmv,
                            tier.max_declared_value,
                            tier.min_cards,
                            int(tier.requires_membership),
                            tier.turnaround_days,
                            int(tier.is_jumbo),
                            int(tier.enabled),
                            now,
                        ),
                    )
                    written += 1
                else:
                    cursor = conn.execute(
                        """
                        INSERT OR IGNORE INTO grading_tiers (
                            grader_id, name, fee, fee_pct_fmv, max_declared_value, min_cards,
                            requires_membership, turnaround_days, is_jumbo, enabled, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            grader_id,
                            tier.name,
                            tier.fee,
                            tier.fee_pct_fmv,
                            tier.max_declared_value,
                            tier.min_cards,
                            int(tier.requires_membership),
                            tier.turnaround_days,
                            int(tier.is_jumbo),
                            int(tier.enabled),
                            now,
                        ),
                    )
                    written += cursor.rowcount

        return written

    def list_graders(self) -> list[GraderInfo]:
        """Return all configured grading companies."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, code, name, default_shipping_per_card FROM graders ORDER BY id"
            ).fetchall()
        return [
            GraderInfo(
                id=int(row["id"]),
                code=row["code"],
                name=row["name"],
                default_shipping_per_card=float(row["default_shipping_per_card"]),
            )
            for row in rows
        ]

    def get_grading_tiers(
        self,
        grader: str,
        *,
        include_disabled: bool = False,
    ) -> list[GradingTier]:
        """Load live grading service tiers for a grader from SQLite."""
        query = """
            SELECT
                t.id,
                g.code AS grader,
                t.name,
                t.fee,
                t.fee_pct_fmv,
                t.max_declared_value,
                t.min_cards,
                t.requires_membership,
                t.turnaround_days,
                t.is_jumbo,
                t.enabled
            FROM grading_tiers t
            JOIN graders g ON g.id = t.grader_id
            WHERE g.code = ?
        """
        params: list[object] = [grader.strip().upper()]
        if not include_disabled:
            query += " AND t.enabled = 1"
        query += " ORDER BY t.is_jumbo, (t.max_declared_value IS NULL), t.max_declared_value, t.fee"

        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()

        return [
            GradingTier(
                id=int(row["id"]),
                grader=row["grader"],
                name=row["name"],
                fee=float(row["fee"]),
                fee_pct_fmv=float(row["fee_pct_fmv"]),
                max_declared_value=(
                    float(row["max_declared_value"])
                    if row["max_declared_value"] is not None
                    else None
                ),
                min_cards=int(row["min_cards"]),
                requires_membership=bool(row["requires_membership"]),
                turnaround_days=row["turnaround_days"],
                is_jumbo=bool(row["is_jumbo"]),
                enabled=bool(row["enabled"]),
            )
            for row in rows
        ]

    def upsert_grading_tier(self, tier: GradingTier) -> int:
        """Create or update a grading service tier directly in SQLite (admin/UI edits)."""
        now = _utc_now_iso()
        with self.connect() as conn:
            grader_id = self._get_or_create_grader(conn, tier.grader)
            conn.execute(
                """
                INSERT INTO grading_tiers (
                    grader_id, name, fee, fee_pct_fmv, max_declared_value, min_cards,
                    requires_membership, turnaround_days, is_jumbo, enabled, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grader_id, name) DO UPDATE SET
                    fee = excluded.fee,
                    fee_pct_fmv = excluded.fee_pct_fmv,
                    max_declared_value = excluded.max_declared_value,
                    min_cards = excluded.min_cards,
                    requires_membership = excluded.requires_membership,
                    turnaround_days = excluded.turnaround_days,
                    is_jumbo = excluded.is_jumbo,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    grader_id,
                    tier.name.strip(),
                    tier.fee,
                    tier.fee_pct_fmv,
                    tier.max_declared_value,
                    tier.min_cards,
                    int(tier.requires_membership),
                    tier.turnaround_days,
                    int(tier.is_jumbo),
                    int(tier.enabled),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM grading_tiers WHERE grader_id = ? AND name = ?",
                (grader_id, tier.name.strip()),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def update_grader_shipping(self, grader: str, default_shipping_per_card: float) -> None:
        """Update a grader's default per-card shipping/insurance estimate in SQLite."""
        if default_shipping_per_card < 0:
            raise ValueError("Shipping cost cannot be negative.")
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE graders SET default_shipping_per_card = ? WHERE code = ?",
                (default_shipping_per_card, grader.strip().upper()),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Grader {grader!r} not found.")

    def get_or_create_owner(self, name: str) -> int:
        cleaned = name.strip()
        with self.connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO owners (name, created_at) VALUES (?, ?)",
                (cleaned, _utc_now_iso()),
            )
            row = conn.execute("SELECT id FROM owners WHERE name = ?", (cleaned,)).fetchone()
            assert row is not None
            return int(row["id"])

    def _get_or_create_set(self, conn: sqlite3.Connection, name: str) -> int:
        conn.execute("INSERT OR IGNORE INTO sets (name) VALUES (?)", (name,))
        row = conn.execute("SELECT id FROM sets WHERE name = ?", (name,)).fetchone()
        assert row is not None
        return int(row["id"])

    def _get_or_create_variant(self, conn: sqlite3.Connection, name: str) -> int:
        conn.execute("INSERT OR IGNORE INTO variants (name) VALUES (?)", (name,))
        row = conn.execute("SELECT id FROM variants WHERE name = ?", (name,)).fetchone()
        assert row is not None
        return int(row["id"])

    def _get_or_create_language(self, conn: sqlite3.Connection, code: str) -> int:
        upper = code.strip().upper()
        conn.execute(
            "INSERT OR IGNORE INTO languages (code, name) VALUES (?, ?)",
            (upper, upper),
        )
        row = conn.execute("SELECT id FROM languages WHERE code = ?", (upper,)).fetchone()
        assert row is not None
        return int(row["id"])

    def _get_or_create_provider(self, conn: sqlite3.Connection, code: str) -> int:
        cleaned = code.strip().lower()
        conn.execute(
            "INSERT OR IGNORE INTO providers (code, name, daily_limit) VALUES (?, ?, NULL)",
            (cleaned, cleaned),
        )
        row = conn.execute("SELECT id FROM providers WHERE code = ?", (cleaned,)).fetchone()
        assert row is not None
        return int(row["id"])

    def _get_or_create_card(
        self, conn: sqlite3.Connection, item: NormalizedInventoryRow
    ) -> int:
        set_id = self._get_or_create_set(conn, item.set_name)
        variant_id = self._get_or_create_variant(conn, item.variant)
        language_id = self._get_or_create_language(conn, item.language)

        conn.execute(
            """
            INSERT OR IGNORE INTO cards (
                set_id, card_number, local_number, printed_total,
                name, variant_id, language_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                set_id,
                item.card_number,
                item.local_number,
                item.printed_total,
                item.name,
                variant_id,
                language_id,
            ),
        )
        row = conn.execute(
            """
            SELECT id FROM cards
            WHERE set_id = ?
              AND card_number = ?
              AND name = ?
              AND variant_id = ?
              AND language_id = ?
            """,
            (set_id, item.card_number, item.name, variant_id, language_id),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def sync_inventory(
        self,
        rows: list[NormalizedInventoryRow],
        *,
        owner_id: int = 1,
        source_sheet: str | None = None,
        replace_sheet: bool = True,
    ) -> dict[str, int]:
        """Upsert normalized cards and write inventory rows atomically.

        When ``replace_sheet`` is True and ``source_sheet`` is provided, existing inventory
        rows for ``(owner_id, source_sheet)`` are replaced while keeping ``cards`` and
        cached ``card_prices`` intact.
        """
        now = _utc_now_iso()
        unique_card_ids: set[int] = set()

        with self.connect() as conn:
            if replace_sheet and source_sheet is not None:
                conn.execute(
                    "DELETE FROM inventory WHERE owner_id = ? AND source_sheet = ?",
                    (owner_id, source_sheet),
                )

            for item in rows:
                card_id = self._get_or_create_card(conn, item)
                unique_card_ids.add(card_id)
                sheet_name = source_sheet if source_sheet is not None else item.source_sheet
                conn.execute(
                    """
                    INSERT INTO inventory (
                        owner_id, card_id, quantity, is_slabbed, existing_grade,
                        condition, source_sheet, source_row_id, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_id,
                        card_id,
                        item.quantity,
                        int(item.is_slabbed),
                        item.existing_grade,
                        item.condition.value,
                        sheet_name,
                        item.source_row_id,
                        now,
                    ),
                )

        return {
            "unique_cards": len(unique_card_ids),
            "inventory_rows": len(rows),
        }

    def set_card_match(
        self,
        card_id: int,
        *,
        provider: str,
        provider_card_id: str,
        confidence: float,
        locked: bool = False,
    ) -> None:
        """Store matched provider metadata for a card (respecting locked overrides)."""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT match_locked FROM cards WHERE id = ?",
                (card_id,),
            ).fetchone()
            if existing is None:
                raise ValueError(f"Card id {card_id} not found.")
            if existing["match_locked"] and not locked:
                return
            provider_id = self._get_or_create_provider(conn, provider)
            conn.execute(
                """
                UPDATE cards
                SET provider_id = ?,
                    provider_card_id = ?,
                    match_confidence = ?,
                    match_locked = ?
                WHERE id = ?
                """,
                (provider_id, provider_card_id, confidence, int(locked), card_id),
            )

    def save_price_quote(self, card_id: int, quote: PriceQuote) -> int:
        """Append a market price snapshot for a card."""
        with self.connect() as conn:
            provider_id = self._get_or_create_provider(conn, quote.provider)
            cursor = conn.execute(
                """
                INSERT INTO card_prices (
                    card_id, provider_id, ungraded_price, graded_prices_json, fetched_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    card_id,
                    provider_id,
                    quote.ungraded_price,
                    json.dumps(quote.graded_prices),
                    quote.fetched_at.isoformat(),
                ),
            )
            assert cursor.lastrowid is not None
            return int(cursor.lastrowid)

    def get_latest_price(
        self,
        card_id: int,
        *,
        provider: str | None = None,
        ttl_hours: float | None = None,
    ) -> PriceQuote | None:
        """Return the most recent cached price quote if within ``ttl_hours``."""
        query = """
            SELECT p.code AS provider, cp.ungraded_price, cp.graded_prices_json, cp.fetched_at
            FROM card_prices cp
            JOIN providers p ON p.id = cp.provider_id
            WHERE cp.card_id = ?
        """
        params: list[object] = [card_id]
        if provider is not None:
            query += " AND p.code = ?"
            params.append(provider.strip().lower())
        query += " ORDER BY cp.fetched_at DESC, cp.id DESC LIMIT 1"

        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()

        if row is None:
            return None

        fetched_at = datetime.fromisoformat(row["fetched_at"])
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=UTC)

        if ttl_hours is not None:
            cutoff = datetime.now(UTC) - timedelta(hours=ttl_hours)
            if fetched_at < cutoff:
                return None

        return PriceQuote(
            provider=row["provider"],
            ungraded_price=row["ungraded_price"],
            graded_prices=json.loads(row["graded_prices_json"]),
            fetched_at=fetched_at,
        )

    def increment_api_usage(
        self,
        provider: str,
        *,
        count: int = 1,
        usage_date: str | None = None,
    ) -> int:
        """Increment daily API request counter and return the updated total."""
        day = usage_date or datetime.now(UTC).date().isoformat()
        with self.connect() as conn:
            provider_id = self._get_or_create_provider(conn, provider)
            conn.execute(
                """
                INSERT INTO api_usage (date, provider_id, calls_used)
                VALUES (?, ?, ?)
                ON CONFLICT(date, provider_id) DO UPDATE SET
                    calls_used = calls_used + excluded.calls_used
                """,
                (day, provider_id, count),
            )
            row = conn.execute(
                "SELECT calls_used FROM api_usage WHERE date = ? AND provider_id = ?",
                (day, provider_id),
            ).fetchone()
            assert row is not None
            return int(row["calls_used"])

    def get_api_usage(self, provider: str, *, usage_date: str | None = None) -> int:
        day = usage_date or datetime.now(UTC).date().isoformat()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT u.calls_used
                FROM api_usage u
                JOIN providers p ON p.id = u.provider_id
                WHERE u.date = ? AND p.code = ?
                """,
                (day, provider.strip().lower()),
            ).fetchone()
            return int(row["calls_used"]) if row is not None else 0

    def list_catalog_cards(
        self,
        *,
        owner_id: int | None = None,
        source_sheet: str | None = None,
    ) -> list[CardCatalogRecord]:
        """Return unique cards from ``cards`` (optionally scoped to an owner/sheet)."""
        query = """
            SELECT DISTINCT
                c.id AS card_id,
                c.card_number,
                c.local_number,
                c.printed_total,
                c.name,
                s.id AS set_id,
                s.name AS set_name,
                s.canonical_name AS canonical_set_name,
                v.name AS variant,
                l.code AS language_code,
                l.name AS language_name,
                p.code AS matched_provider,
                c.provider_card_id,
                c.match_confidence,
                c.match_locked
            FROM cards c
            JOIN sets s ON s.id = c.set_id
            JOIN variants v ON v.id = c.variant_id
            JOIN languages l ON l.id = c.language_id
            LEFT JOIN providers p ON p.id = c.provider_id
        """
        params: list[object] = []
        if owner_id is not None or source_sheet is not None:
            query += " JOIN inventory i ON i.card_id = c.id WHERE 1 = 1"
            if owner_id is not None:
                query += " AND i.owner_id = ?"
                params.append(owner_id)
            if source_sheet is not None:
                query += " AND i.source_sheet = ?"
                params.append(source_sheet)
        query += " ORDER BY c.id"

        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()

        return [
            CardCatalogRecord(
                card_id=int(row["card_id"]),
                card_number=row["card_number"],
                local_number=row["local_number"],
                printed_total=row["printed_total"],
                name=row["name"],
                set_id=int(row["set_id"]),
                set_name=row["set_name"],
                canonical_set_name=row["canonical_set_name"],
                variant=row["variant"],
                language_code=row["language_code"],
                language_name=row["language_name"],
                matched_provider=row["matched_provider"],
                provider_card_id=row["provider_card_id"],
                match_confidence=(
                    float(row["match_confidence"])
                    if row["match_confidence"] is not None
                    else None
                ),
                match_locked=bool(row["match_locked"]),
            )
            for row in rows
        ]

    def load_inventory_df(
        self,
        *,
        owner_id: int = 1,
        source_sheet: str | None = None,
    ) -> pl.DataFrame:
        """Load the joined ``v_inventory_latest`` view directly into a Polars DataFrame."""
        query = "SELECT * FROM v_inventory_latest WHERE owner_id = ?"
        params: list[object] = [owner_id]
        if source_sheet is not None:
            query += " AND source_sheet = ?"
            params.append(source_sheet)
        query += " ORDER BY source_row_id, inventory_id"

        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()

        if not rows:
            return pl.DataFrame(
                schema={
                    "inventory_id": pl.Int64,
                    "owner_id": pl.Int64,
                    "owner_name": pl.String,
                    "card_id": pl.Int64,
                    "card_number": pl.String,
                    "local_number": pl.String,
                    "printed_total": pl.String,
                    "name": pl.String,
                    "set_id": pl.Int64,
                    "set_name": pl.String,
                    "canonical_set_name": pl.String,
                    "variant_id": pl.Int64,
                    "variant": pl.String,
                    "language_id": pl.Int64,
                    "language_code": pl.String,
                    "language_name": pl.String,
                    "quantity": pl.Int64,
                    "is_slabbed": pl.Boolean,
                    "existing_grade": pl.Float64,
                    "condition": pl.String,
                    "source_sheet": pl.String,
                    "source_row_id": pl.Int64,
                    "updated_at": pl.String,
                    "matched_provider_id": pl.Int64,
                    "matched_provider": pl.String,
                    "provider_card_id": pl.String,
                    "match_confidence": pl.Float64,
                    "match_locked": pl.Boolean,
                    "price_provider_id": pl.Int64,
                    "price_provider": pl.String,
                    "ungraded_price": pl.Float64,
                    "graded_prices_json": pl.String,
                    "price_fetched_at": pl.String,
                }
            )

        records = [dict(r) for r in rows]
        df = pl.from_dicts(records, infer_schema_length=None)
        return df.with_columns(
            pl.col("is_slabbed").cast(pl.Boolean),
            pl.col("match_locked").cast(pl.Boolean),
            pl.col("existing_grade").cast(pl.Float64),
            pl.col("ungraded_price").cast(pl.Float64),
            pl.col("match_confidence").cast(pl.Float64),
        )
