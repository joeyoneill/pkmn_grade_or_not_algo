"""End-to-end analysis pipeline joining SQLite inventory/prices in Polars with grading math."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import polars as pl

from pkmn.db import Database
from pkmn.grading import compare_graders, evaluate_card_grading, evaluate_slab
from pkmn.ingest import ingest_csv_to_db
from pkmn.matcher import CardMatcher
from pkmn.models import (
    Condition,
    GradingEvaluation,
    GradingSettings,
    GradingTier,
    IngestResult,
    MatchResult,
    PriceQuote,
    Recommendation,
)
from pkmn.providers.base import PriceProvider

_UNGRADED_SCHEMA: dict[str, type[pl.DataType]] = {
    "inventory_id": pl.Int64,
    "card_id": pl.Int64,
    "source_row_id": pl.Int64,
    "card_number": pl.String,
    "name": pl.String,
    "set_name": pl.String,
    "variant": pl.String,
    "language": pl.String,
    "quantity": pl.Int64,
    "condition": pl.String,
    "grade_range": pl.String,
    "grader": pl.String,
    "ungraded_price": pl.Float64,
    "min_grade": pl.Int64,
    "min_graded_price": pl.Float64,
    "min_tier": pl.String,
    "min_cost": pl.Float64,
    "min_net_profit": pl.Float64,
    "min_grading_roi": pl.Float64,
    "mid_grade": pl.Int64,
    "mid_graded_price": pl.Float64,
    "mid_tier": pl.String,
    "mid_cost": pl.Float64,
    "mid_net_profit": pl.Float64,
    "mid_grading_roi": pl.Float64,
    "total_mid_net_profit": pl.Float64,
    "max_grade": pl.Int64,
    "max_graded_price": pl.Float64,
    "max_tier": pl.String,
    "max_cost": pl.Float64,
    "max_net_profit": pl.Float64,
    "max_grading_roi": pl.Float64,
    "recommendation": pl.String,
    "reason": pl.String,
    "match_confidence": pl.Float64,
    "match_locked": pl.Boolean,
    "price_provider": pl.String,
    "graded_prices_json": pl.String,
}

_SLABBED_SCHEMA: dict[str, type[pl.DataType]] = {
    "inventory_id": pl.Int64,
    "card_id": pl.Int64,
    "source_row_id": pl.Int64,
    "card_number": pl.String,
    "name": pl.String,
    "set_name": pl.String,
    "variant": pl.String,
    "language": pl.String,
    "quantity": pl.Int64,
    "existing_grade": pl.Float64,
    "condition": pl.String,
    "grader": pl.String,
    "ungraded_price": pl.Float64,
    "estimated_slab_value": pl.Float64,
    "is_interpolated": pl.Boolean,
    "slab_premium": pl.Float64,
    "total_slab_value": pl.Float64,
    "price_provider": pl.String,
    "graded_prices_json": pl.String,
}

_REVIEW_SCHEMA: dict[str, type[pl.DataType]] = {
    "card_id": pl.Int64,
    "card_number": pl.String,
    "name": pl.String,
    "set_name": pl.String,
    "variant": pl.String,
    "language": pl.String,
    "matched_provider": pl.String,
    "provider_card_id": pl.String,
    "match_confidence": pl.Float64,
    "match_locked": pl.Boolean,
    "ungraded_price": pl.Float64,
    "review_reason": pl.String,
}


@dataclass
class AnalysisReport:
    """Complete grading analysis output across ungraded candidates, slabs, and review queue."""

    ungraded_df: pl.DataFrame
    slabbed_df: pl.DataFrame
    review_df: pl.DataFrame
    summary: dict[str, Any]
    match_results: list[MatchResult] = field(default_factory=list)


def _parse_graded_prices(raw_json: str | None) -> dict[str, dict[str, float]]:
    if not raw_json:
        return {}
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    normalized: dict[str, dict[str, float]] = {}
    for grader_key, grades in parsed.items():
        if isinstance(grades, dict):
            normalized[str(grader_key).upper()] = {
                str(g): float(v) for g, v in grades.items() if isinstance(v, (int, float))
            }
    return normalized


def _pick_best_evaluation(evaluations: dict[str, GradingEvaluation]) -> GradingEvaluation:
    def sort_key(ev: GradingEvaluation) -> tuple[int, float, float]:
        mid = ev.mid_outcome.net_profit
        high = ev.max_outcome.net_profit
        has_data = 1 if (mid is not None or high is not None) else 0
        return (
            has_data,
            mid if mid is not None else float("-inf"),
            high if high is not None else float("-inf"),
        )

    return max(evaluations.values(), key=sort_key)


def _build_tiers_map(db: Database, grader: str) -> dict[str, list[GradingTier]]:
    code = grader.strip().upper()
    if code == "BEST":
        result: dict[str, list[GradingTier]] = {}
        for g in db.list_graders():
            tiers = db.get_grading_tiers(g.code)
            if tiers:
                result[g.code] = tiers
        return result
    return {code: db.get_grading_tiers(code)}


def _compute_summary(
    ungraded_df: pl.DataFrame,
    slabbed_df: pl.DataFrame,
    review_df: pl.DataFrame,
) -> dict[str, Any]:
    def _count_verdict(verdict: Recommendation) -> int:
        if ungraded_df.is_empty():
            return 0
        return int(ungraded_df.filter(pl.col("recommendation") == verdict.value).height)

    ungraded_total_qty = int(ungraded_df["quantity"].sum()) if not ungraded_df.is_empty() else 0
    total_raw_value = (
        round(
            float(
                ungraded_df.select(
                    (pl.col("ungraded_price").fill_null(0.0) * pl.col("quantity")).sum()
                ).item()
            ),
            2,
        )
        if not ungraded_df.is_empty()
        else 0.0
    )

    strong_df = (
        ungraded_df.filter(pl.col("recommendation") == Recommendation.STRONG_GRADE.value)
        if not ungraded_df.is_empty()
        else ungraded_df
    )
    recommended_grading_cost = (
        round(
            float(
                strong_df.select(
                    (pl.col("mid_cost").fill_null(0.0) * pl.col("quantity")).sum()
                ).item()
            ),
            2,
        )
        if not strong_df.is_empty()
        else 0.0
    )
    recommended_mid_net_profit = (
        round(
            float(strong_df.select(pl.col("total_mid_net_profit").fill_null(0.0).sum()).item()),
            2,
        )
        if not strong_df.is_empty()
        else 0.0
    )

    slabbed_total_qty = int(slabbed_df["quantity"].sum()) if not slabbed_df.is_empty() else 0
    total_slabbed_value = (
        round(
            float(slabbed_df.select(pl.col("total_slab_value").fill_null(0.0).sum()).item()),
            2,
        )
        if not slabbed_df.is_empty()
        else 0.0
    )
    total_slabbed_raw = (
        round(
            float(
                slabbed_df.select(
                    (pl.col("ungraded_price").fill_null(0.0) * pl.col("quantity")).sum()
                ).item()
            ),
            2,
        )
        if not slabbed_df.is_empty()
        else 0.0
    )

    return {
        "ungraded_holdings": ungraded_df.height,
        "ungraded_total_qty": ungraded_total_qty,
        "strong_grade_count": _count_verdict(Recommendation.STRONG_GRADE),
        "speculative_count": _count_verdict(Recommendation.SPECULATIVE),
        "keep_raw_count": _count_verdict(Recommendation.KEEP_RAW),
        "needs_review_count": _count_verdict(Recommendation.NEEDS_REVIEW),
        "total_raw_value": total_raw_value,
        "recommended_grading_cost": recommended_grading_cost,
        "recommended_mid_net_profit": recommended_mid_net_profit,
        "slabbed_holdings": slabbed_df.height,
        "slabbed_total_qty": slabbed_total_qty,
        "total_slabbed_value": total_slabbed_value,
        "total_slabbed_raw": total_slabbed_raw,
        "total_slabbed_premium": round(total_slabbed_value - total_slabbed_raw, 2),
        "review_cards_count": review_df.height,
    }


def analyze_inventory(
    db: Database,
    *,
    owner_id: int = 1,
    source_sheet: str | None = None,
    grader: str = "PSA",
    settings: GradingSettings | None = None,
    auto_match_threshold: float = 80.0,
    match_results: list[MatchResult] | None = None,
) -> AnalysisReport:
    """Analyze stored SQLite inventory + latest prices into Polars DataFrames (0 API calls)."""
    active_settings = settings or GradingSettings()
    grader_code = grader.strip().upper()
    tiers_by_grader = _build_tiers_map(db, grader_code)
    if not tiers_by_grader:
        raise ValueError(f"No enabled grading tiers found in SQLite for grader {grader_code!r}.")

    inv_df = db.load_inventory_df(owner_id=owner_id, source_sheet=source_sheet)

    ungraded_records: list[dict[str, Any]] = []
    slabbed_records: list[dict[str, Any]] = []
    review_by_card_id: dict[int, dict[str, Any]] = {}

    for rec in inv_df.iter_rows(named=True):
        card_id = int(rec["card_id"])
        graded_by_grader = _parse_graded_prices(rec["graded_prices_json"])
        ungraded_price = rec["ungraded_price"]
        qty = int(rec["quantity"])
        is_slabbed = bool(rec["is_slabbed"])
        condition = Condition.from_str(str(rec["condition"]))

        # Track cards needing match/price review (deduplicated per card_id)
        if card_id not in review_by_card_id:
            reasons: list[str] = []
            if not rec["match_locked"]:
                if not rec["provider_card_id"]:
                    reasons.append("Unmatched card")
                elif (
                    rec["match_confidence"] is not None
                    and float(rec["match_confidence"]) < auto_match_threshold
                ):
                    reasons.append(f"Low match confidence ({float(rec['match_confidence']):.1f})")
            if ungraded_price is None:
                reasons.append("Missing ungraded price")
            elif not graded_by_grader:
                reasons.append("Missing graded comps")

            if reasons:
                review_by_card_id[card_id] = {
                    "card_id": card_id,
                    "card_number": rec["card_number"],
                    "name": rec["name"],
                    "set_name": rec["set_name"],
                    "variant": rec["variant"],
                    "language": rec["language_code"],
                    "matched_provider": rec["matched_provider"],
                    "provider_card_id": rec["provider_card_id"],
                    "match_confidence": rec["match_confidence"],
                    "match_locked": bool(rec["match_locked"]),
                    "ungraded_price": ungraded_price,
                    "review_reason": "; ".join(reasons),
                }

        if is_slabbed:
            slab_grader = "PSA" if grader_code == "BEST" else grader_code
            existing_grade = (
                float(rec["existing_grade"]) if rec["existing_grade"] is not None else 1.0
            )
            slab_val = evaluate_slab(
                existing_grade=existing_grade,
                graded_prices=graded_by_grader.get(slab_grader, {}),
                ungraded_price=ungraded_price,
                grader=slab_grader,
                quantity=qty,
            )
            slabbed_records.append(
                {
                    "inventory_id": int(rec["inventory_id"]),
                    "card_id": card_id,
                    "source_row_id": rec["source_row_id"],
                    "card_number": rec["card_number"],
                    "name": rec["name"],
                    "set_name": rec["set_name"],
                    "variant": rec["variant"],
                    "language": rec["language_code"],
                    "quantity": qty,
                    "existing_grade": existing_grade,
                    "condition": condition.value,
                    "grader": slab_val.grader,
                    "ungraded_price": slab_val.ungraded_price,
                    "estimated_slab_value": slab_val.estimated_slab_value,
                    "is_interpolated": slab_val.is_interpolated,
                    "slab_premium": slab_val.slab_premium,
                    "total_slab_value": slab_val.total_slab_value,
                    "price_provider": rec["price_provider"],
                    "graded_prices_json": rec["graded_prices_json"] or "{}",
                }
            )
            continue

        if grader_code == "BEST":
            all_evals = compare_graders(
                condition=condition,
                ungraded_price=ungraded_price,
                graded_prices_by_grader=graded_by_grader,
                tiers_by_grader=tiers_by_grader,
                settings=active_settings,
                quantity=qty,
            )
            ev = _pick_best_evaluation(all_evals)
        else:
            ev = evaluate_card_grading(
                condition=condition,
                ungraded_price=ungraded_price,
                graded_prices=graded_by_grader.get(grader_code, {}),
                tiers=tiers_by_grader[grader_code],
                grader=grader_code,
                settings=active_settings,
                quantity=qty,
            )

        min_g, _, max_g = ev.grade_range
        grade_range_str = f"{min_g}" if min_g == max_g else f"{min_g}-{max_g}"
        ungraded_records.append(
            {
                "inventory_id": int(rec["inventory_id"]),
                "card_id": card_id,
                "source_row_id": rec["source_row_id"],
                "card_number": rec["card_number"],
                "name": rec["name"],
                "set_name": rec["set_name"],
                "variant": rec["variant"],
                "language": rec["language_code"],
                "quantity": qty,
                "condition": condition.value,
                "grade_range": grade_range_str,
                "grader": ev.grader,
                "ungraded_price": ev.ungraded_price,
                "min_grade": ev.min_outcome.grade,
                "min_graded_price": ev.min_outcome.graded_price,
                "min_tier": ev.min_outcome.tier_name,
                "min_cost": ev.min_outcome.total_grading_cost,
                "min_net_profit": ev.min_outcome.net_profit,
                "min_grading_roi": ev.min_outcome.grading_roi,
                "mid_grade": ev.mid_outcome.grade,
                "mid_graded_price": ev.mid_outcome.graded_price,
                "mid_tier": ev.mid_outcome.tier_name,
                "mid_cost": ev.mid_outcome.total_grading_cost,
                "mid_net_profit": ev.mid_outcome.net_profit,
                "mid_grading_roi": ev.mid_outcome.grading_roi,
                "total_mid_net_profit": ev.total_mid_net_profit,
                "max_grade": ev.max_outcome.grade,
                "max_graded_price": ev.max_outcome.graded_price,
                "max_tier": ev.max_outcome.tier_name,
                "max_cost": ev.max_outcome.total_grading_cost,
                "max_net_profit": ev.max_outcome.net_profit,
                "max_grading_roi": ev.max_outcome.grading_roi,
                "recommendation": ev.recommendation.value,
                "reason": ev.reason,
                "match_confidence": rec["match_confidence"],
                "match_locked": bool(rec["match_locked"]),
                "price_provider": rec["price_provider"],
                "graded_prices_json": rec["graded_prices_json"] or "{}",
            }
        )

    ungraded_df = (
        pl.DataFrame(ungraded_records, schema=_UNGRADED_SCHEMA)
        if ungraded_records
        else pl.DataFrame(schema=_UNGRADED_SCHEMA)
    )
    if not ungraded_df.is_empty():
        ungraded_df = ungraded_df.sort(
            by=["mid_net_profit", "max_net_profit", "ungraded_price"],
            descending=[True, True, True],
            nulls_last=True,
        )

    slabbed_df = (
        pl.DataFrame(slabbed_records, schema=_SLABBED_SCHEMA)
        if slabbed_records
        else pl.DataFrame(schema=_SLABBED_SCHEMA)
    )
    if not slabbed_df.is_empty():
        slabbed_df = slabbed_df.sort(
            by=["total_slab_value", "existing_grade"],
            descending=[True, True],
            nulls_last=True,
        )

    review_records = list(review_by_card_id.values())
    review_df = (
        pl.DataFrame(review_records, schema=_REVIEW_SCHEMA)
        if review_records
        else pl.DataFrame(schema=_REVIEW_SCHEMA)
    )

    summary = _compute_summary(ungraded_df, slabbed_df, review_df)
    return AnalysisReport(
        ungraded_df=ungraded_df,
        slabbed_df=slabbed_df,
        review_df=review_df,
        summary=summary,
        match_results=match_results or [],
    )


async def sync_and_analyze_csv(
    source: str | Path | bytes | BinaryIO,
    db: Database,
    provider: PriceProvider,
    *,
    owner_id: int = 1,
    source_sheet: str | None = None,
    grader: str = "PSA",
    settings: GradingSettings | None = None,
    resolutions: dict[int, dict[Condition | str, int]] | None = None,
    force_refresh: bool = False,
    auto_match_threshold: float = 80.0,
    price_ttl_hours: float = 24.0,
) -> tuple[IngestResult, AnalysisReport | None]:
    """Ingest a CSV, sync stale/unmatched card prices via ``provider``, and run analysis.

    Returns ``(ingest_result, None)`` without touching the DB or provider when the CSV
    contains unresolved ambiguous multi-condition rows.
    """
    sheet_name = source_sheet
    if sheet_name is None and isinstance(source, (str, Path)):
        sheet_name = Path(source).name

    ingest_result, stats = ingest_csv_to_db(
        source,
        db,
        owner_id=owner_id,
        source_sheet=sheet_name,
        resolutions=resolutions,
    )
    if stats is None:
        return ingest_result, None

    catalog_cards = db.list_catalog_cards(owner_id=owner_id, source_sheet=sheet_name)
    matcher = CardMatcher(
        db,
        provider,
        auto_match_threshold=auto_match_threshold,
        price_ttl_hours=price_ttl_hours,
    )
    match_results = await matcher.sync_cards(catalog_cards, force_refresh=force_refresh)

    report = analyze_inventory(
        db,
        owner_id=owner_id,
        source_sheet=sheet_name,
        grader=grader,
        settings=settings,
        auto_match_threshold=auto_match_threshold,
        match_results=match_results,
    )
    return ingest_result, report


def save_manual_price_override(
    db: Database,
    card_id: int,
    *,
    ungraded_price: float | None,
    graded_prices: dict[str, dict[str, float]],
) -> None:
    """Persist a user-supplied manual price quote and lock the card under provider ``manual``."""
    db.set_card_match(
        card_id,
        provider="manual",
        provider_card_id=f"manual-{card_id}",
        confidence=100.0,
        locked=True,
    )
    db.save_price_quote(
        card_id,
        PriceQuote(
            provider="manual",
            ungraded_price=ungraded_price,
            graded_prices=graded_prices,
        ),
    )
