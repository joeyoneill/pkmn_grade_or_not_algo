"""Tests for grading tier upcharges, FMV %, jumbo handling, profit, ROI, verdicts, and slabs."""

from pathlib import Path

import pytest

from pkmn.db import Database
from pkmn.grading import (
    CONDITION_GRADE_RANGES,
    compare_graders,
    evaluate_card_grading,
    evaluate_slab,
    load_seed_grading_config,
    select_tier,
)
from pkmn.models import Condition, GradingSettings, GradingTier, Recommendation


def _sample_psa_tiers() -> list[GradingTier]:
    """Deterministic fixture tiers for unit math independent of live TOML edits."""
    return [
        GradingTier(
            grader="PSA",
            name="Bulk",
            fee=30.0,
            max_declared_value=500.0,
            min_cards=15,
            requires_membership=True,
        ),
        GradingTier(grader="PSA", name="Value", fee=40.0, max_declared_value=500.0),
        GradingTier(grader="PSA", name="Standard", fee=60.0, max_declared_value=1000.0),
        GradingTier(grader="PSA", name="Express", fee=200.0, max_declared_value=2500.0),
        GradingTier(grader="PSA", name="Premier", fee=600.0, max_declared_value=10000.0),
        GradingTier(grader="PSA", name="Premium Unlimited", fee=9999.0),
    ]


def test_condition_grade_ranges_match_spec() -> None:
    assert CONDITION_GRADE_RANGES[Condition.EXCELLENT] == (8, 9, 10)
    assert CONDITION_GRADE_RANGES[Condition.GOOD] == (6, 7, 8)
    assert CONDITION_GRADE_RANGES[Condition.MID] == (4, 5, 6)
    assert CONDITION_GRADE_RANGES[Condition.POOR] == (2, 3, 4)
    assert CONDITION_GRADE_RANGES[Condition.DAMAGED] == (1, 1, 1)


def test_select_tier_declared_value_upcharge_boundaries() -> None:
    tiers = _sample_psa_tiers()

    assert select_tier(499.0, tiers, include_membership=False).name == "Value"
    assert select_tier(500.0, tiers, include_membership=False).name == "Value"
    assert select_tier(501.0, tiers, include_membership=False).name == "Standard"
    assert select_tier(1000.0, tiers, include_membership=False).name == "Standard"
    assert select_tier(2400.0, tiers, include_membership=False).name == "Express"
    assert select_tier(6000.0, tiers, include_membership=False).name == "Premier"
    assert select_tier(250000.0, tiers, include_membership=False).name == "Premium Unlimited"

    # Membership + bulk toggle behavior
    assert select_tier(450.0, tiers, include_membership=True).name == "Bulk"
    assert select_tier(450.0, tiers, include_membership=True, include_bulk=False).name == "Value"


def test_seed_toml_jumbo_fmv_and_uncapped_bgs_behavior() -> None:
    """Verify real config/grading_tiers.toml handles CGC Jumbo, CGC +1% FMV, and uncapped BGS."""
    seed = load_seed_grading_config()
    psa = [t for t in seed.tiers if t.grader == "PSA"]
    cgc = [t for t in seed.tiers if t.grader == "CGC"]
    bgs = [t for t in seed.tiers if t.grader == "BGS"]

    # PSA Premier covers $6,000, Premium 10 covers $500,000
    assert select_tier(6000.0, psa).name == "Premier"
    assert select_tier(500000.0, psa).name == "Premium 10"

    # Standard CGC cards must NEVER pick Jumbo Card ($20, is_jumbo=True)
    assert select_tier(5000.0, cgc, is_jumbo=False).name == "Express"
    assert select_tier(50000.0, cgc, is_jumbo=False).name == "WalkThrough"
    assert select_tier(5000.0, cgc, is_jumbo=True).name == "Jumbo Card"

    # Above $100k, CGC picks Unlimited Value ($300 + 1% FMV)
    cgc_unlimited = select_tier(150000.0, cgc, is_jumbo=False)
    assert cgc_unlimited.name == "Unlimited Value"
    assert cgc_unlimited.effective_fee(150000.0) == 1800.0

    # BGS has no declared-value caps, so cheapest speed tier (Base) applies at any value
    assert select_tier(50.0, bgs).name == "Base"
    assert select_tier(10000.0, bgs).name == "Base"


def test_evaluate_card_strong_grade_with_dynamic_upcharges() -> None:
    tiers = _sample_psa_tiers()
    settings = GradingSettings(shipping_per_card=5.0, marketplace_fee_pct=0.0)

    # Raw $300 -> PSA 8 = $450 (Value $40), PSA 9 = $750 (Standard $60), PSA 10 = $2,200 (Express $200)
    ev = evaluate_card_grading(
        condition=Condition.EXCELLENT,
        ungraded_price=300.0,
        graded_prices={"8": 450.0, "9": 750.0, "10": 2200.0},
        tiers=tiers,
        grader="PSA",
        settings=settings,
        quantity=2,
    )

    assert ev.recommendation == Recommendation.STRONG_GRADE
    assert ev.min_outcome.tier_name == "Value"
    assert ev.min_outcome.total_grading_cost == 45.0
    assert ev.min_outcome.net_profit == 105.0

    assert ev.mid_outcome.tier_name == "Standard"
    assert ev.mid_outcome.total_grading_cost == 65.0
    assert ev.mid_outcome.net_profit == 385.0
    assert ev.total_mid_net_profit == 770.0

    assert ev.max_outcome.tier_name == "Express"
    assert ev.max_outcome.total_grading_cost == 205.0
    assert ev.max_outcome.net_profit == 1695.0


def test_evaluate_card_speculative_keep_raw_damaged_and_missing_comps() -> None:
    tiers = _sample_psa_tiers()
    settings = GradingSettings(shipping_per_card=5.0)

    # Classic modern Full Art: PSA 8 & 9 lose money, only PSA 10 profits strongly
    spec = evaluate_card_grading(
        condition=Condition.EXCELLENT,
        ungraded_price=40.0,
        graded_prices={"8": 35.0, "9": 55.0, "10": 180.0},
        tiers=tiers,
        settings=settings,
    )
    assert spec.recommendation == Recommendation.SPECULATIVE
    assert spec.min_outcome.net_profit is not None and spec.min_outcome.net_profit < 0
    assert spec.mid_outcome.net_profit is not None and spec.mid_outcome.net_profit < 0
    assert spec.max_outcome.net_profit == 95.0

    # Low-value bulk card: even PSA 10 loses money -> Keep Raw
    bulk = evaluate_card_grading(
        condition=Condition.EXCELLENT,
        ungraded_price=2.0,
        graded_prices={"8": 8.0, "9": 14.0, "10": 35.0},
        tiers=tiers,
        settings=settings,
    )
    assert bulk.recommendation == Recommendation.KEEP_RAW
    assert bulk.max_outcome.net_profit == -12.0

    # Damaged card (grade range 1-1-1)
    damaged = evaluate_card_grading(
        condition=Condition.DAMAGED,
        ungraded_price=15.0,
        graded_prices={"1": 25.0},
        tiers=tiers,
        settings=settings,
    )
    assert damaged.grade_range == (1, 1, 1)
    assert damaged.recommendation == Recommendation.KEEP_RAW

    # Missing comps strictly stay None (never coerced to $0) -> Needs Review
    sparse = evaluate_card_grading(
        condition=Condition.POOR,
        ungraded_price=21.80,
        graded_prices={"9": 200.0},  # No comps for grades 2, 3, or 4
        tiers=tiers,
        settings=settings,
    )
    assert sparse.recommendation == Recommendation.NEEDS_REVIEW
    assert sparse.min_outcome.graded_price is None
    assert sparse.mid_outcome.graded_price is None
    assert sparse.max_outcome.graded_price is None


def test_marketplace_selling_fee_reduces_net_profit() -> None:
    tiers = [GradingTier(grader="PSA", name="Flat", fee=20.0, max_declared_value=500.0)]

    no_fee = evaluate_card_grading(
        condition=Condition.DAMAGED,
        ungraded_price=100.0,
        graded_prices={"1": 200.0},
        tiers=tiers,
        settings=GradingSettings(shipping_per_card=5.0, marketplace_fee_pct=0.0),
    )
    with_ebay = evaluate_card_grading(
        condition=Condition.DAMAGED,
        ungraded_price=100.0,
        graded_prices={"1": 200.0},
        tiers=tiers,
        settings=GradingSettings(shipping_per_card=5.0, marketplace_fee_pct=0.1325),
    )

    assert no_fee.mid_outcome.net_profit == 75.0
    # (200 - 100) * (1 - 0.1325) - 25 = 86.75 - 25 = 61.75
    assert with_ebay.mid_outcome.net_profit == 61.75


def test_evaluate_slab_exact_and_half_grade_interpolation() -> None:
    exact = evaluate_slab(
        existing_grade=5.0,
        graded_prices={"5": 7200.0, "6": 8500.0},
        ungraded_price=6000.0,
        grader="PSA",
    )
    assert exact.estimated_slab_value == 7200.0
    assert not exact.is_interpolated
    assert exact.slab_premium == 1200.0

    interp = evaluate_slab(
        existing_grade=9.5,
        graded_prices={"9": 80.0, "10": 160.0},
        ungraded_price=64.0,
        grader="CGC",
        quantity=2,
    )
    assert interp.estimated_slab_value == 120.0
    assert interp.is_interpolated
    assert interp.slab_premium == 56.0
    assert interp.total_slab_value == 240.0

    exact_half = evaluate_slab(
        existing_grade=9.5,
        graded_prices={"9": 80.0, "9.5": 135.0, "10": 160.0},
        grader="CGC",
    )
    assert exact_half.estimated_slab_value == 135.0
    assert not exact_half.is_interpolated


def test_compare_graders_with_live_sqlite_tiers(tmp_path: Path) -> None:
    db = Database(tmp_path / "pkmn.db")
    db.init_db()

    tiers_by_grader = {
        "PSA": db.get_grading_tiers("PSA"),
        "CGC": db.get_grading_tiers("CGC"),
    }
    results = compare_graders(
        condition=Condition.EXCELLENT,
        ungraded_price=60.0,
        graded_prices_by_grader={
            "PSA": {"8": 85.0, "9": 120.0, "10": 260.0},
            "CGC": {"8": 75.0, "9": 105.0, "10": 210.0},
        },
        tiers_by_grader=tiers_by_grader,
        settings=GradingSettings(shipping_per_card=5.0, include_bulk_tiers=False),
    )

    assert set(results.keys()) == {"PSA", "CGC"}
    assert results["PSA"].mid_outcome.tier_name == "Value"
    assert results["CGC"].mid_outcome.tier_name == "Economy"
    assert results["CGC"].mid_outcome.net_profit is not None
    assert results["PSA"].mid_outcome.net_profit is not None
    assert results["CGC"].mid_outcome.net_profit > results["PSA"].mid_outcome.net_profit


def test_select_tier_raises_when_no_eligible_tiers() -> None:
    disabled_only = [
        GradingTier(grader="BGS", name="Base", fee=17.95, enabled=False)
    ]
    with pytest.raises(ValueError, match="No eligible grading tiers"):
        select_tier(100.0, disabled_only)
