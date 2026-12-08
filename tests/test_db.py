"""Tests for the normalized SQLite database layer and CSV-to-DB round-trip."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from pkmn.db import Database
from pkmn.grading import load_seed_grading_config
from pkmn.ingest import ingest_csv_to_db
from pkmn.models import Condition, GradingTier, PriceQuote

SAMPLE_CSV = Path(__file__).resolve().parents[1] / "data" / "pkmn_slabs_box_sheet.csv"


def test_init_db_seeds_defaults(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()

    with db.connect() as conn:
        owner = conn.execute("SELECT id, name FROM owners WHERE id = 1").fetchone()
        assert owner is not None
        assert owner["name"] == "default"

        langs = {
            row["code"]: row["name"]
            for row in conn.execute("SELECT code, name FROM languages").fetchall()
        }
        assert langs["EN"] == "English"
        assert langs["JP"] == "Japanese"
        assert langs["NL"] == "Not Listed"

        providers = {
            row["code"]: (row["name"], row["daily_limit"])
            for row in conn.execute("SELECT code, name, daily_limit FROM providers").fetchall()
        }
        assert providers["pokemon_price_tracker"] == ("PokemonPriceTracker", 100)
        assert providers["pricecharting"] == ("PriceCharting", None)
        assert providers["tcgapi"] == ("TCG API", None)
        assert providers["manual"] == ("Manual Override", None)

    seed = load_seed_grading_config()
    graders = {g.code: g for g in db.list_graders()}
    assert {g.code for g in seed.graders}.issubset(graders.keys())
    for grader in seed.graders:
        expected_enabled = [t for t in seed.tiers if t.grader == grader.code and t.enabled]
        assert len(db.get_grading_tiers(grader.code)) == len(expected_enabled)


def test_admin_grading_tier_updates_persist_across_reinit_and_reset(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()

    seed = load_seed_grading_config()
    seed_psa_value = next(t for t in seed.tiers if t.grader == "PSA" and t.name == "Value")
    seed_bgs_count = len([t for t in seed.tiers if t.grader == "BGS"])

    # Admin updates PSA Value fee and disables BGS Base
    db.upsert_grading_tier(
        GradingTier(
            grader="PSA",
            name="Value",
            fee=29.99,
            max_declared_value=500.0,
            min_cards=1,
            requires_membership=False,
            enabled=True,
        )
    )
    db.upsert_grading_tier(
        GradingTier(
            grader="BGS",
            name="Base",
            fee=17.95,
            enabled=False,
        )
    )
    db.update_grader_shipping("PSA", 7.50)

    # Re-running init_db() preserves admin edits (overwrite=False)
    db.init_db()
    psa_value = next(t for t in db.get_grading_tiers("PSA") if t.name == "Value")
    assert psa_value.fee == 29.99
    assert all(t.name != "Base" for t in db.get_grading_tiers("BGS"))
    assert len(db.get_grading_tiers("BGS", include_disabled=True)) == seed_bgs_count
    psa_info = next(g for g in db.list_graders() if g.code == "PSA")
    assert psa_info.default_shipping_per_card == 7.50

    # Explicit overwrite=True resets back to config/grading_tiers.toml seed values
    db.seed_grading_tiers(overwrite=True)
    psa_value_reset = next(t for t in db.get_grading_tiers("PSA") if t.name == "Value")
    assert psa_value_reset.fee == seed_psa_value.fee
    assert any(t.name == "Base" for t in db.get_grading_tiers("BGS"))


def test_ingest_sample_csv_to_db_deduplicates_cards_and_is_idempotent(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()

    result, stats = ingest_csv_to_db(SAMPLE_CSV, db)
    assert not result.has_ambiguities
    assert stats is not None
    # 32 rows total, with two `025/025 Mew` slabs sharing a single unique `cards` row
    assert stats["inventory_rows"] == 32
    assert stats["unique_cards"] == 31

    # Verify normalized lookup tables & promo card handling
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 31
        assert conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0] == 32

        promo_set = conn.execute(
            "SELECT id, name FROM sets WHERE name = 'Pokemon Promo'"
        ).fetchone()
        assert promo_set is not None

        porygon = conn.execute(
            "SELECT set_id, card_number, local_number, printed_total FROM cards WHERE name = 'Cool Porygon'"
        ).fetchone()
        assert porygon is not None
        assert porygon["set_id"] == promo_set["id"]
        assert porygon["card_number"] == "15"
        assert porygon["local_number"] == "15"
        assert porygon["printed_total"] is None

        # Distinct Dark Weezing First Edition vs Unlimited stay separate rows in `cards`
        weezings = conn.execute(
            "SELECT id, name FROM cards WHERE card_number = '14/82'"
        ).fetchall()
        assert len(weezings) == 2

    # Save a cached price on Mewtwo Gold Star, then re-import the exact same sheet
    df_before = db.load_inventory_df()
    mewtwo_card_id = int(
        df_before.filter(df_before["name"] == "Mewtwo Gold Star")["card_id"][0]
    )
    db.save_price_quote(
        mewtwo_card_id,
        PriceQuote(
            provider="pokemon_price_tracker",
            ungraded_price=6000.0,
            graded_prices={"PSA": {"5": 7200.0, "6": 8500.0}},
        ),
    )

    _, stats_reimport = ingest_csv_to_db(SAMPLE_CSV, db)
    assert stats_reimport == {"unique_cards": 31, "inventory_rows": 32}

    df_after = db.load_inventory_df()
    assert df_after.height == 32
    mewtwo_row = df_after.filter(df_after["name"] == "Mewtwo Gold Star")
    assert mewtwo_row["ungraded_price"][0] == 6000.0
    assert mewtwo_row["price_provider"][0] == "pokemon_price_tracker"


def test_ambiguous_csv_does_not_write_until_resolved(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()

    csv_bytes = (
        b"No.,Name,Set,Variant,Language,Quantity,Slabbed,Grade,Condition\n"
        b"48/165,Gengar,Pokemon Expedition,Reverse Holo,EN,3,No,,Mid/Good\n"
    )

    result, stats = ingest_csv_to_db(csv_bytes, db, source_sheet="batch.csv")
    assert result.has_ambiguities
    assert stats is None
    assert db.load_inventory_df().height == 0

    _, resolved_stats = ingest_csv_to_db(
        csv_bytes,
        db,
        source_sheet="batch.csv",
        resolutions={1: {Condition.MID: 1, Condition.GOOD: 2}},
    )
    assert resolved_stats == {"unique_cards": 1, "inventory_rows": 2}

    df = db.load_inventory_df()
    assert df.height == 2
    assert df["card_id"].n_unique() == 1
    assert set(zip(df["condition"].to_list(), df["quantity"].to_list(), strict=True)) == {
        ("Mid", 1),
        ("Good", 2),
    }


def test_price_ttl_match_lock_and_api_usage(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()
    ingest_csv_to_db(SAMPLE_CSV, db)

    card_id = int(db.load_inventory_df()["card_id"][0])

    # Locked manual match is protected against non-locked overwrites
    db.set_card_match(
        card_id,
        provider="pokemon_price_tracker",
        provider_card_id="ppt-manual-1",
        confidence=100.0,
        locked=True,
    )
    db.set_card_match(
        card_id,
        provider="pokemon_price_tracker",
        provider_card_id="ppt-auto-999",
        confidence=75.0,
        locked=False,
    )
    with db.connect() as conn:
        row = conn.execute(
            """
            SELECT c.provider_card_id, c.match_locked, p.code AS provider_code
            FROM cards c
            JOIN providers p ON p.id = c.provider_id
            WHERE c.id = ?
            """,
            (card_id,),
        ).fetchone()
        assert row["provider_card_id"] == "ppt-manual-1"
        assert row["match_locked"] == 1
        assert row["provider_code"] == "pokemon_price_tracker"

    # Price TTL checks & multi-provider coexistence
    old_time = datetime.now(UTC) - timedelta(hours=48)
    db.save_price_quote(
        card_id,
        PriceQuote(
            provider="pokemon_price_tracker",
            ungraded_price=100.0,
            graded_prices={"PSA": {"9": 250.0}},
            fetched_at=old_time,
        ),
    )
    assert db.get_latest_price(card_id, provider="pokemon_price_tracker", ttl_hours=24) is None
    assert db.get_latest_price(card_id, provider="pokemon_price_tracker", ttl_hours=72) is not None

    db.save_price_quote(
        card_id,
        PriceQuote(
            provider="pricecharting",
            ungraded_price=110.0,
            graded_prices={"PSA": {"9": 265.0}, "CGC": {"9": 220.0}},
        ),
    )
    pc_quote = db.get_latest_price(card_id, provider="pricecharting", ttl_hours=24)
    assert pc_quote is not None
    assert pc_quote.ungraded_price == 110.0
    assert pc_quote.graded_prices["CGC"]["9"] == 220.0

    # Daily API usage counter
    assert db.get_api_usage("pokemon_price_tracker", usage_date="2026-12-08") == 0
    assert db.increment_api_usage("pokemon_price_tracker", count=5, usage_date="2026-12-08") == 5
    assert db.increment_api_usage("pokemon_price_tracker", count=3, usage_date="2026-12-08") == 8
    assert db.get_api_usage("pokemon_price_tracker", usage_date="2026-12-08") == 8
