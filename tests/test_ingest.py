"""Tests for Polars CSV ingestion, card number parsing, and multi-condition handling."""

from pathlib import Path

import pytest

from pkmn.ingest import (
    ingest_csv,
    parse_card_number,
    rows_to_polars,
    split_slabbed,
)
from pkmn.models import Condition

SAMPLE_CSV = Path(__file__).resolve().parents[1] / "data" / "pkmn_slabs_box_sheet.csv"


def test_parse_card_number_variants() -> None:
    standard = parse_card_number("103/110")
    assert (standard.card_number, standard.local_number, standard.printed_total) == (
        "103/110",
        "103",
        "110",
    )

    holo_num = parse_card_number(" H7/H32 ")
    assert (holo_num.card_number, holo_num.local_number, holo_num.printed_total) == (
        "H7/H32",
        "H7",
        "H32",
    )

    promo_trailing_slash = parse_card_number("15/")
    assert (
        promo_trailing_slash.card_number,
        promo_trailing_slash.local_number,
        promo_trailing_slash.printed_total,
    ) == ("15", "15", None)

    jp_vintage = parse_card_number("157/")
    assert (jp_vintage.card_number, jp_vintage.local_number, jp_vintage.printed_total) == (
        "157",
        "157",
        None,
    )

    swsh_promo = parse_card_number("SWSH144")
    assert (swsh_promo.card_number, swsh_promo.local_number, swsh_promo.printed_total) == (
        "SWSH144",
        "SWSH144",
        None,
    )


def test_ingest_sample_csv_cleans_all_32_rows() -> None:
    result = ingest_csv(SAMPLE_CSV)

    assert result.total_input_rows == 32
    assert not result.has_ambiguities
    assert len(result.rows) == 32

    df = rows_to_polars(result.rows)
    ungraded_df, slabbed_df = split_slabbed(df)

    assert slabbed_df.height == 4
    assert ungraded_df.height == 28

    # Check half-grades and exact slabbed values
    assert slabbed_df["existing_grade"].to_list() == [5.0, 6.5, 9.0, 9.5]
    assert ungraded_df["existing_grade"].null_count() == 28

    # Check whitespace stripping & normalization on tricky rows
    mew_rows = [r for r in result.rows if r.name == "Mew"]
    assert len(mew_rows) == 2
    assert all(r.set_name == "Pokemon Celebrations" for r in mew_rows)

    geeta = next(r for r in result.rows if r.name == "Geeta")
    assert geeta.set_name == "Pokemon Obsidian Flames"
    assert geeta.quantity == 2
    assert geeta.condition == Condition.EXCELLENT

    electrode = next(r for r in result.rows if r.name == "Electrode")
    assert electrode.card_number == "H7/H32"
    assert electrode.local_number == "H7"
    assert electrode.printed_total == "H32"

    cool_porygon = next(r for r in result.rows if r.name == "Cool Porygon")
    assert cool_porygon.card_number == "15"
    assert cool_porygon.local_number == "15"
    assert cool_porygon.printed_total is None

    jp_cards = [r for r in result.rows if r.language == "JP"]
    assert len(jp_cards) == 2
    assert {r.name for r in jp_cards} == {"Typhlosion Incorrect Damage", "Heatran"}


def test_multi_condition_unambiguous_splits_and_groups() -> None:
    csv_bytes = (
        b"No.,Name,Set,UG Cost (11/15/26),Variant,Language,Quantity,Slabbed,Grade,Condition\n"
        b"48/165,Gengar,Pokemon Expedition,$318.00,Reverse Holo,EN,2,No,,Mid/Good\n"
        b"9/165,Dragonite,Pokemon Expedition,$500.00,Holofoil,EN,3,No,,Mid/Good/Good\n"
        b"188/197,Geeta,Pokemon Obsidian Flames,$0.12,Holofoil,EN,2,No,,Excellent\n"
    )

    result = ingest_csv(csv_bytes, source_sheet="multi.csv")
    assert not result.has_ambiguities
    assert result.total_input_rows == 3
    assert len(result.rows) == 5

    gengar_rows = {(r.condition, r.quantity, r.source_row_id) for r in result.rows if r.name == "Gengar"}
    assert gengar_rows == {(Condition.MID, 1, 1), (Condition.GOOD, 1, 1)}

    dragonite_rows = {
        (r.condition, r.quantity, r.source_row_id) for r in result.rows if r.name == "Dragonite"
    }
    assert dragonite_rows == {(Condition.MID, 1, 2), (Condition.GOOD, 2, 2)}

    geeta_rows = {(r.condition, r.quantity, r.source_row_id) for r in result.rows if r.name == "Geeta"}
    assert geeta_rows == {(Condition.EXCELLENT, 2, 3)}


def test_multi_condition_ambiguous_stops_and_resolves() -> None:
    csv_bytes = (
        b"No.,Name,Set,Variant,Language,Quantity,Slabbed,Grade,Condition\n"
        b"48/165,Gengar,Pokemon Expedition,Reverse Holo,EN,3,No,,Mid/Good\n"
        b"196/193,Sprigatito,Pokemon Paldea Evolved,Full Art,EN,1,No,,Excellent\n"
    )

    result = ingest_csv(csv_bytes, source_sheet="ambiguous.csv")
    assert result.has_ambiguities
    assert len(result.rows) == 1
    assert len(result.ambiguous_rows) == 1

    amb = result.ambiguous_rows[0]
    assert amb.source_row_id == 1
    assert amb.quantity == 3
    assert amb.candidate_conditions == [Condition.MID, Condition.GOOD]

    # Wrong sum must fail validation
    with pytest.raises(ValueError, match="sum to 2, expected 3"):
        result.resolve_ambiguities({1: {Condition.MID: 1, Condition.GOOD: 1}})

    # Valid resolution produces normalized rows
    resolved = result.resolve_ambiguities({1: {Condition.MID: 1, Condition.GOOD: 2}})
    assert len(resolved) == 3
    gengar_counts = {(r.condition, r.quantity) for r in resolved if r.name == "Gengar"}
    assert gengar_counts == {(Condition.MID, 1), (Condition.GOOD, 2)}


def test_missing_required_column_raises() -> None:
    bad_csv = b"No.,Name,Set\n103/110,Mewtwo Gold Star,Pokemon Holon Phantoms\n"
    with pytest.raises(ValueError, match="missing required columns"):
        ingest_csv(bad_csv)
