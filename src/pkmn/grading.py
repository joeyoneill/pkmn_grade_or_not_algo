"""Grading economics engine: tier/upcharge selection, Min/Mid/Max profit, ROI, and verdicts."""

import math
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pkmn.models import (
    Condition,
    GradeOutcome,
    GraderInfo,
    GradingEvaluation,
    GradingSettings,
    GradingTier,
    Recommendation,
    SlabValuation,
)

DEFAULT_TIERS_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "grading_tiers.toml"

type GradePriceMap = Mapping[str, float] | Mapping[int, float] | Mapping[int | str, float]

CONDITION_GRADE_RANGES: dict[Condition, tuple[int, int, int]] = {
    Condition.EXCELLENT: (8, 9, 10),
    Condition.GOOD: (6, 7, 8),
    Condition.MID: (4, 5, 6),
    Condition.POOR: (2, 3, 4),
    Condition.DAMAGED: (1, 1, 1),
}


@dataclass(frozen=True)
class SeedGradingConfig:
    """Parsed contents of ``config/grading_tiers.toml`` used to seed SQLite."""

    settings: GradingSettings
    graders: list[GraderInfo]
    tiers: list[GradingTier]


def load_seed_grading_config(path: Path | str | None = None) -> SeedGradingConfig:
    """Load default settings, graders, and service tiers from a TOML seed file."""
    config_path = Path(path) if path is not None else DEFAULT_TIERS_CONFIG_PATH
    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    defaults = raw.get("defaults", {})
    thresholds = raw.get("thresholds", {})
    settings = GradingSettings(
        shipping_per_card=float(defaults.get("shipping_per_card", 5.0)),
        marketplace_fee_pct=float(defaults.get("marketplace_fee_pct", 0.0)),
        include_membership_tiers=bool(defaults.get("include_membership_tiers", False)),
        include_bulk_tiers=bool(defaults.get("include_bulk_tiers", True)),
        strong_grade_min_mid_profit=float(thresholds.get("strong_grade_min_mid_profit", 25.0)),
        strong_grade_max_min_loss=float(thresholds.get("strong_grade_max_min_loss", -15.0)),
        speculative_min_max_profit=float(thresholds.get("speculative_min_max_profit", 40.0)),
    )

    graders: list[GraderInfo] = []
    tiers: list[GradingTier] = []
    for grader_code, grader_cfg in raw.get("graders", {}).items():
        code = grader_code.strip().upper()
        graders.append(
            GraderInfo(
                code=code,
                name=str(grader_cfg.get("name", code)),
                default_shipping_per_card=float(
                    grader_cfg.get("default_shipping_per_card", settings.shipping_per_card)
                ),
            )
        )
        for tier_cfg in grader_cfg.get("tiers", []):
            raw_cap = tier_cfg.get("max_declared_value")
            tiers.append(
                GradingTier(
                    grader=code,
                    name=str(tier_cfg["name"]),
                    fee=float(tier_cfg["fee"]),
                    fee_pct_fmv=float(tier_cfg.get("fee_pct_fmv", 0.0)),
                    max_declared_value=float(raw_cap) if raw_cap is not None else None,
                    min_cards=int(tier_cfg.get("min_cards", 1)),
                    requires_membership=bool(tier_cfg.get("requires_membership", False)),
                    turnaround_days=(
                        str(tier_cfg["turnaround_days"])
                        if tier_cfg.get("turnaround_days") is not None
                        else None
                    ),
                    is_jumbo=bool(tier_cfg.get("is_jumbo", False)),
                    enabled=bool(tier_cfg.get("enabled", True)),
                )
            )

    return SeedGradingConfig(settings=settings, graders=graders, tiers=tiers)


def select_tier(
    declared_value: float,
    tiers: Sequence[GradingTier],
    *,
    include_membership: bool = False,
    include_bulk: bool = True,
    is_jumbo: bool = False,
) -> GradingTier:
    """Select the cheapest eligible service tier covering ``declared_value``.

    Models grading company upcharges automatically: if ``declared_value`` exceeds a lower
    tier's ``max_declared_value``, the next valid tier is selected. Standard cards only
    match non-jumbo tiers (``is_jumbo=False``) and vice versa.
    """
    if declared_value < 0:
        raise ValueError(f"Declared value cannot be negative ({declared_value}).")

    eligible = [
        tier
        for tier in tiers
        if tier.enabled
        and tier.is_jumbo == is_jumbo
        and (include_membership or not tier.requires_membership)
        and (include_bulk or tier.min_cards == 1)
    ]
    if not eligible:
        raise ValueError("No eligible grading tiers available for the current settings.")

    matching = [
        tier
        for tier in eligible
        if tier.max_declared_value is None or declared_value <= tier.max_declared_value
    ]
    if matching:
        # Prefer the lowest effective fee (base fee + FMV %) covering declared_value,
        # breaking ties by lowest declared-value cap (uncapped last) and lowest min_cards.
        return min(
            matching,
            key=lambda t: (
                t.effective_fee(declared_value),
                t.max_declared_value is None,
                t.max_declared_value or float("inf"),
                t.min_cards,
            ),
        )

    # Fallback if declared value exceeds every finite tier cap and no uncapped tier exists
    return max(eligible, key=lambda t: (t.max_declared_value or 0.0, t.effective_fee(declared_value)))


def _lookup_grade_price(
    graded_prices: GradePriceMap,
    grade: int | float,
) -> float | None:
    """Retrieve a price for an integer or decimal grade from string- or int-keyed maps."""
    candidates: list[int | str] = []
    if isinstance(grade, int) or grade.is_integer():
        int_grade = int(grade)
        candidates.extend([int_grade, str(int_grade), f"{int_grade:.1f}"])
    else:
        candidates.append(f"{grade:g}")

    for key in candidates:
        val = graded_prices.get(key)  # type: ignore[arg-type]
        if val is not None:
            return float(val)
    return None


def _compute_outcome(
    grade: int,
    graded_price: float | None,
    ungraded_price: float | None,
    tiers: Sequence[GradingTier],
    settings: GradingSettings,
    *,
    is_jumbo: bool = False,
) -> GradeOutcome:
    if graded_price is None:
        return GradeOutcome(
            grade=grade,
            graded_price=None,
            shipping_cost=settings.shipping_per_card,
        )

    tier = select_tier(
        graded_price,
        tiers,
        include_membership=settings.include_membership_tiers,
        include_bulk=settings.include_bulk_tiers,
        is_jumbo=is_jumbo,
    )
    tier_fee = tier.effective_fee(graded_price)
    total_cost = round(tier_fee + settings.shipping_per_card, 2)

    if ungraded_price is None:
        return GradeOutcome(
            grade=grade,
            graded_price=round(graded_price, 2),
            tier_name=tier.name,
            tier_fee=tier_fee,
            shipping_cost=round(settings.shipping_per_card, 2),
            total_grading_cost=total_cost,
        )

    keep_pct = 1.0 - settings.marketplace_fee_pct
    net_profit = round((graded_price * keep_pct) - (ungraded_price * keep_pct) - total_cost, 2)
    grading_roi = round(net_profit / total_cost, 4) if total_cost > 0 else None
    total_capital = ungraded_price + total_cost
    total_capital_roi = round(net_profit / total_capital, 4) if total_capital > 0 else None

    return GradeOutcome(
        grade=grade,
        graded_price=round(graded_price, 2),
        tier_name=tier.name,
        tier_fee=tier_fee,
        shipping_cost=round(settings.shipping_per_card, 2),
        total_grading_cost=total_cost,
        net_profit=net_profit,
        grading_roi=grading_roi,
        total_capital_roi=total_capital_roi,
    )


def _classify_recommendation(
    ungraded_price: float | None,
    min_outcome: GradeOutcome,
    mid_outcome: GradeOutcome,
    max_outcome: GradeOutcome,
    settings: GradingSettings,
) -> tuple[Recommendation, str]:
    if ungraded_price is None:
        return Recommendation.NEEDS_REVIEW, "Missing live ungraded market price."

    min_p = min_outcome.net_profit
    mid_p = mid_outcome.net_profit
    max_p = max_outcome.net_profit

    if min_p is None and mid_p is None and max_p is None:
        return Recommendation.NEEDS_REVIEW, "No graded sales comps available in expected range."

    if min_p is not None and min_p > 0:
        return (
            Recommendation.STRONG_GRADE,
            f"Profitable even at worst-case grade {min_outcome.grade} (+${min_p:,.2f}).",
        )

    if (
        mid_p is not None
        and mid_p >= settings.strong_grade_min_mid_profit
        and (min_p is None or min_p >= settings.strong_grade_max_min_loss)
    ):
        return (
            Recommendation.STRONG_GRADE,
            f"Strong mid-grade {mid_outcome.grade} profit (+${mid_p:,.2f}) with limited downside.",
        )

    if mid_p is not None and mid_p > 0:
        return (
            Recommendation.SPECULATIVE,
            f"Mid-grade {mid_outcome.grade} profits (+${mid_p:,.2f}), "
            f"but low-grade {min_outcome.grade} carries downside.",
        )

    if max_p is not None and max_p >= settings.speculative_min_max_profit:
        return (
            Recommendation.SPECULATIVE,
            f"Upside play: profits at max grade {max_outcome.grade} (+${max_p:,.2f}).",
        )

    if max_p is not None and max_p <= 0:
        return (
            Recommendation.KEEP_RAW,
            f"Unprofitable even at max grade {max_outcome.grade} (${max_p:,.2f}).",
        )

    if mid_p is not None and mid_p <= 0 and max_p is not None:
        return (
            Recommendation.KEEP_RAW,
            f"Mid-grade {mid_outcome.grade} loses (${mid_p:,.2f}) and max-grade upside "
            f"(+${max_p:,.2f}) is below threshold.",
        )

    return (
        Recommendation.NEEDS_REVIEW,
        "Incomplete graded comps across expected grade range.",
    )


def evaluate_card_grading(
    *,
    condition: Condition,
    ungraded_price: float | None,
    graded_prices: GradePriceMap,
    tiers: Sequence[GradingTier],
    grader: str = "PSA",
    settings: GradingSettings | None = None,
    quantity: int = 1,
    is_jumbo: bool = False,
    condition_ranges: Mapping[Condition, tuple[int, int, int]] | None = None,
) -> GradingEvaluation:
    """Evaluate Min / Mid / Max grading economics and verdict for an ungraded holding."""
    active_settings = settings or GradingSettings()
    ranges = condition_ranges or CONDITION_GRADE_RANGES
    min_g, mid_g, max_g = ranges[condition]

    min_outcome = _compute_outcome(
        min_g,
        _lookup_grade_price(graded_prices, min_g),
        ungraded_price,
        tiers,
        active_settings,
        is_jumbo=is_jumbo,
    )
    mid_outcome = _compute_outcome(
        mid_g,
        _lookup_grade_price(graded_prices, mid_g),
        ungraded_price,
        tiers,
        active_settings,
        is_jumbo=is_jumbo,
    )
    max_outcome = _compute_outcome(
        max_g,
        _lookup_grade_price(graded_prices, max_g),
        ungraded_price,
        tiers,
        active_settings,
        is_jumbo=is_jumbo,
    )

    recommendation, reason = _classify_recommendation(
        ungraded_price,
        min_outcome,
        mid_outcome,
        max_outcome,
        active_settings,
    )

    total_mid_profit = (
        round(mid_outcome.net_profit * quantity, 2)
        if mid_outcome.net_profit is not None
        else None
    )

    return GradingEvaluation(
        grader=grader.strip().upper(),
        condition=condition,
        grade_range=(min_g, mid_g, max_g),
        ungraded_price=round(ungraded_price, 2) if ungraded_price is not None else None,
        min_outcome=min_outcome,
        mid_outcome=mid_outcome,
        max_outcome=max_outcome,
        recommendation=recommendation,
        reason=reason,
        quantity=quantity,
        total_mid_net_profit=total_mid_profit,
    )


def evaluate_slab(
    *,
    existing_grade: float,
    graded_prices: GradePriceMap,
    ungraded_price: float | None = None,
    grader: str = "PSA",
    quantity: int = 1,
) -> SlabValuation:
    """Estimate current market value of an already-slabbed card (supporting half-grades)."""
    exact = _lookup_grade_price(graded_prices, existing_grade)
    is_interpolated = False
    estimated: float | None = exact

    if estimated is None and not float(existing_grade).is_integer():
        low_grade = math.floor(existing_grade)
        high_grade = math.ceil(existing_grade)
        low_price = _lookup_grade_price(graded_prices, low_grade)
        high_price = _lookup_grade_price(graded_prices, high_grade)
        if low_price is not None and high_price is not None:
            weight = existing_grade - low_grade
            estimated = low_price + weight * (high_price - low_price)
            is_interpolated = True

    rounded_est = round(estimated, 2) if estimated is not None else None
    rounded_raw = round(ungraded_price, 2) if ungraded_price is not None else None
    slab_premium = (
        round(rounded_est - rounded_raw, 2)
        if rounded_est is not None and rounded_raw is not None
        else None
    )
    total_slab_value = round(rounded_est * quantity, 2) if rounded_est is not None else None

    return SlabValuation(
        grader=grader.strip().upper(),
        existing_grade=existing_grade,
        estimated_slab_value=rounded_est,
        is_interpolated=is_interpolated,
        ungraded_price=rounded_raw,
        slab_premium=slab_premium,
        quantity=quantity,
        total_slab_value=total_slab_value,
    )


def compare_graders(
    *,
    condition: Condition,
    ungraded_price: float | None,
    graded_prices_by_grader: Mapping[str, GradePriceMap],
    tiers_by_grader: Mapping[str, Sequence[GradingTier]],
    settings: GradingSettings | None = None,
    quantity: int = 1,
) -> dict[str, GradingEvaluation]:
    """Evaluate a card across multiple grading companies for side-by-side comparison."""
    results: dict[str, GradingEvaluation] = {}
    for grader_code, tiers in tiers_by_grader.items():
        code = grader_code.strip().upper()
        results[code] = evaluate_card_grading(
            condition=condition,
            ungraded_price=ungraded_price,
            graded_prices=graded_prices_by_grader.get(code, {}),
            tiers=tiers,
            grader=code,
            settings=settings,
            quantity=quantity,
        )
    return results
