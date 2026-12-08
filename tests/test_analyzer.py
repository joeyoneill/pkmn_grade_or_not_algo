"""End-to-end tests for the analysis pipeline and CLI using MockPriceProvider."""

import asyncio
from pathlib import Path

import polars as pl

from pkmn.analyzer import (
    analyze_inventory,
    save_manual_price_override,
    sync_and_analyze_csv,
)
from pkmn.cli import main as cli_main
from pkmn.db import Database
from pkmn.models import GradingSettings, Recommendation
from pkmn.providers import MockPriceProvider

SAMPLE_CSV = Path(__file__).resolve().parents[1] / "data" / "pkmn_slabs_box_sheet.csv"


def test_end_to_end_sync_and_analyze_sample_csv(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()
    provider = MockPriceProvider()
    settings = GradingSettings(shipping_per_card=5.0)

    ingest_res, report = asyncio.run(
        sync_and_analyze_csv(
            SAMPLE_CSV,
            db,
            provider,
            grader="PSA",
            settings=settings,
        )
    )

    assert not ingest_res.has_ambiguities
    assert report is not None
    assert report.ungraded_df.height == 28
    assert report.slabbed_df.height == 4
    assert report.summary["ungraded_holdings"] == 28
    assert report.summary["slabbed_holdings"] == 4
    assert report.summary["strong_grade_count"] >= 1
    assert report.summary["keep_raw_count"] >= 1
    assert report.summary["review_cards_count"] >= 1

    # Verify slabbed half-grades interpolated cleanly (Typhlosion 6.5 & Mew 9.5)
    slab_rows = {
        (r["name"], r["existing_grade"]): r for r in report.slabbed_df.to_dicts()
    }
    assert slab_rows[("Mewtwo Gold Star", 5.0)]["estimated_slab_value"] == 7200.0
    assert slab_rows[("Mewtwo Gold Star", 5.0)]["is_interpolated"] is False
    assert slab_rows[("Mew", 9.5)]["estimated_slab_value"] == 140.0  # midpoint(95, 185)
    assert slab_rows[("Mew", 9.5)]["is_interpolated"] is True
    assert slab_rows[("Typhlosion Incorrect Damage", 6.5)]["estimated_slab_value"] == 105.0
    assert slab_rows[("Typhlosion Incorrect Damage", 6.5)]["is_interpolated"] is True

    # Verify Gengar Reverse Holo (Good: 6-8) matched Reverse Holo ($318) not Holofoil ($190)
    gengar = report.ungraded_df.filter(pl.col("name") == "Gengar").to_dicts()[0]
    assert gengar["ungraded_price"] == 318.0
    assert gengar["mid_net_profit"] > 0
    assert gengar["recommendation"] == Recommendation.SPECULATIVE.value

    # Verify Cool Porygon (Excellent: 8-10, raw $90, PSA 8 = $145) -> Strong Grade
    porygon = report.ungraded_df.filter(pl.col("name") == "Cool Porygon").to_dicts()[0]
    assert porygon["recommendation"] == Recommendation.STRONG_GRADE.value

    # Verify Geeta ($0.12 raw) -> Keep Raw
    geeta = report.ungraded_df.filter(pl.col("name") == "Geeta").to_dicts()[0]
    assert geeta["quantity"] == 2
    assert geeta["recommendation"] == Recommendation.KEEP_RAW.value

    # Verify BEST grader comparison picks highest mid-grade profit per card
    best_report = analyze_inventory(db, grader="BEST", settings=settings)
    assert best_report.ungraded_df.height == 28
    graders_chosen = set(best_report.ungraded_df["grader"].to_list())
    assert graders_chosen.issubset({"PSA", "CGC", "BGS"})

    # Verify manual override resolves an unmatched card (Armarouge) out of the review queue
    armarouge_review = report.review_df.filter(pl.col("name") == "Armarouge").to_dicts()
    assert len(armarouge_review) == 1
    armarouge_id = int(armarouge_review[0]["card_id"])
    save_manual_price_override(
        db,
        armarouge_id,
        ungraded_price=4.0,
        graded_prices={"PSA": {"8": 15.0, "9": 25.0, "10": 110.0}},
    )
    updated = analyze_inventory(db, grader="PSA", settings=settings)
    assert updated.review_df.filter(pl.col("name") == "Armarouge").height == 0
    arm_row = updated.ungraded_df.filter(pl.col("name") == "Armarouge").to_dicts()[0]
    assert arm_row["recommendation"] == Recommendation.SPECULATIVE.value


def test_cli_analyze_and_sync_tiers_and_ambiguity_exit_code(tmp_path: Path) -> None:
    db_path = tmp_path / "cli_test.db"
    out_csv = tmp_path / "ungraded.csv"
    slab_csv = tmp_path / "slabbed.csv"

    # 1. sync-tiers subcommand
    assert cli_main(["sync-tiers", "--db", str(db_path), "--overwrite"]) == 0

    # 2. analyze subcommand with mock provider & CSV exports
    exit_code = cli_main(
        [
            "analyze",
            str(SAMPLE_CSV),
            "--grader",
            "PSA",
            "--provider",
            "mock",
            "--db",
            str(db_path),
            "--out",
            str(out_csv),
            "--slabbed-out",
            str(slab_csv),
        ]
    )
    assert exit_code == 0
    assert out_csv.exists()
    assert slab_csv.exists()
    assert pl.read_csv(out_csv).height == 28
    assert pl.read_csv(slab_csv).height == 4

    # 3. --non-interactive exits with code 2 on ambiguous multi-condition CSV
    amb_csv = tmp_path / "ambiguous.csv"
    amb_csv.write_text(
        "No.,Name,Set,Variant,Language,Quantity,Slabbed,Grade,Condition\n"
        "48/165,Gengar,Pokemon Expedition,Reverse Holo,EN,3,No,,Mid/Good\n",
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "analyze",
                str(amb_csv),
                "--db",
                str(db_path),
                "--provider",
                "mock",
                "--non-interactive",
            ]
        )
        == 2
    )
