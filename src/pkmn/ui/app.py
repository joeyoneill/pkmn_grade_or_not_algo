"""Lightweight 3-tab Streamlit app for local CSV upload, price syncing, and grading ROI."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import polars as pl
import streamlit as st
from dotenv import load_dotenv

from pkmn.analyzer import (
    AnalysisReport,
    analyze_inventory,
    save_manual_price_override,
    sync_and_analyze_csv,
)
from pkmn.db import DEFAULT_DB_PATH, Database
from pkmn.grading import compare_graders
from pkmn.ingest import ingest_csv
from pkmn.matcher import rank_candidates
from pkmn.models import Condition, GradingSettings, GradingTier, IngestResult
from pkmn.providers import ProviderError, get_provider

load_dotenv()

SAMPLE_CSV_PATH = Path(__file__).resolve().parents[3] / "data" / "pkmn_slabs_box_sheet.csv"


def _fmt_money(val: float | None) -> str:
    if val is None:
        return "N/A"
    sign = "-" if val < 0 else ""
    return f"{sign}${abs(val):,.2f}"


def _parse_graded_json(raw: str | None) -> dict[str, dict[str, float]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(k).upper(): {str(g): float(v) for g, v in vmap.items() if isinstance(v, (int, float))}
        for k, vmap in parsed.items()
        if isinstance(vmap, dict)
    }


def _render_ambiguity_gate(
    preview: IngestResult,
    sheet_key: str,
) -> dict[int, dict[Condition | str, int]] | None:
    """Pause analysis and ask user to assign counts for ambiguous multi-condition rows."""
    st.warning(
        f"Found **{len(preview.ambiguous_rows)}** ambiguous multi-condition row(s). "
        "Assign exact copy counts per condition before syncing prices."
    )
    resolved: dict[int, dict[Condition | str, int]] = {}
    all_valid = True

    with st.form(f"ambiguity_form_{sheet_key}"):
        for amb in preview.ambiguous_rows:
            st.markdown(
                f"**Row {amb.source_row_id}: {amb.name}** ({amb.set_name} #{amb.card_number}) — "
                f"Quantity: `{amb.quantity}` | Raw Condition: `{amb.raw_condition}`"
            )
            cols = st.columns(len(amb.candidate_conditions))
            row_counts: dict[Condition | str, int] = {}
            for idx, cond in enumerate(amb.candidate_conditions):
                default_val = 1 if idx < amb.quantity else 0
                qty = cols[idx].number_input(
                    f"{cond.value}",
                    min_value=0,
                    max_value=amb.quantity,
                    value=default_val,
                    step=1,
                    key=f"amb_{sheet_key}_{amb.source_row_id}_{cond.value}",
                )
                row_counts[cond] = int(qty)

            total = sum(row_counts.values())
            if total != amb.quantity:
                st.error(f"Counts sum to {total}, expected {amb.quantity}.")
                all_valid = False
            resolved[amb.source_row_id] = row_counts

        submitted = st.form_submit_button("Confirm Condition Counts", type="primary")
        if submitted and all_valid:
            st.session_state[f"resolutions_{sheet_key}"] = resolved
            st.rerun()

    saved: dict[int, dict[Condition | str, int]] | None = st.session_state.get(
        f"resolutions_{sheet_key}"
    )
    return saved


def _render_admin_tier_editor(db: Database, grader_code: str) -> None:
    if grader_code == "BEST":
        target_grader = st.selectbox("Edit tiers for grader", ["PSA", "CGC", "BGS"], key="admin_g")
    else:
        target_grader = grader_code

    tiers = db.get_grading_tiers(target_grader, include_disabled=True)
    tier_rows = [
        {
            "name": t.name,
            "fee": t.fee,
            "fee_pct_fmv": t.fee_pct_fmv,
            "max_declared_value": t.max_declared_value,
            "min_cards": t.min_cards,
            "requires_membership": t.requires_membership,
            "turnaround_days": t.turnaround_days or "",
            "is_jumbo": t.is_jumbo,
            "enabled": t.enabled,
        }
        for t in tiers
    ]
    edited = st.data_editor(
        tier_rows,
        num_rows="dynamic",
        width="stretch",
        key=f"tier_editor_{target_grader}",
    )

    col_save, col_reset = st.columns(2)
    if col_save.button("Save Tiers to DB", key=f"save_tiers_{target_grader}"):
        saved_count = 0
        for row in edited:
            name = str(row.get("name") or "").strip()
            if not name:
                continue
            raw_cap = row.get("max_declared_value")
            cap = float(raw_cap) if raw_cap not in (None, "", 0, 0.0) else None
            db.upsert_grading_tier(
                GradingTier(
                    grader=target_grader,
                    name=name,
                    fee=float(row.get("fee") or 0.0),
                    fee_pct_fmv=float(row.get("fee_pct_fmv") or 0.0),
                    max_declared_value=cap,
                    min_cards=max(1, int(row.get("min_cards") or 1)),
                    requires_membership=bool(row.get("requires_membership", False)),
                    turnaround_days=str(row.get("turnaround_days") or "") or None,
                    is_jumbo=bool(row.get("is_jumbo", False)),
                    enabled=bool(row.get("enabled", True)),
                )
            )
            saved_count += 1
        st.success(f"Saved {saved_count} {target_grader} tier(s) to SQLite.")
        st.rerun()

    if col_reset.button("Reset from TOML", key=f"reset_tiers_{target_grader}"):
        db.seed_grading_tiers(overwrite=True)
        st.info("Reset all grading tiers from config/grading_tiers.toml.")
        st.rerun()


def _render_recommendations_tab(
    report: AnalysisReport,
    db: Database,
    settings: GradingSettings,
) -> None:
    s = report.summary
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Ungraded Cards", f"{s['ungraded_total_qty']}", f"{s['ungraded_holdings']} rows")
    m2.metric(
        "Recommended",
        f"{s['strong_grade_count']} Strong",
        f"{s['speculative_count']} Speculative",
    )
    m3.metric("Total Raw Value", _fmt_money(s["total_raw_value"]))
    m4.metric("Strong Grade Cost", _fmt_money(s["recommended_grading_cost"]))
    m5.metric("Est. Mid-Grade Profit", _fmt_money(s["recommended_mid_net_profit"]))

    df = report.ungraded_df
    if df.is_empty():
        st.info("No ungraded cards (`Slabbed = No`) in the active sheet.")
        return

    # Filter bar
    f1, f2, f3, f4 = st.columns(4)
    verdicts = sorted(df["recommendation"].unique().to_list())
    sets = sorted(df["set_name"].unique().to_list())
    langs = sorted(df["language"].unique().to_list())
    conds = sorted(df["condition"].unique().to_list())

    sel_verdicts = f1.multiselect("Verdict", verdicts, default=verdicts)
    sel_sets = f2.multiselect("Set", sets)
    sel_langs = f3.multiselect("Language", langs, default=langs)
    sel_conds = f4.multiselect("Condition", conds, default=conds)

    filtered = df.filter(
        pl.col("recommendation").is_in(sel_verdicts)
        & pl.col("language").is_in(sel_langs)
        & pl.col("condition").is_in(sel_conds)
    )
    if sel_sets:
        filtered = filtered.filter(pl.col("set_name").is_in(sel_sets))

    display_cols = [
        "card_number",
        "name",
        "set_name",
        "variant",
        "language",
        "quantity",
        "condition",
        "grade_range",
        "grader",
        "ungraded_price",
        "min_graded_price",
        "mid_graded_price",
        "max_graded_price",
        "mid_tier",
        "mid_cost",
        "min_net_profit",
        "mid_net_profit",
        "max_net_profit",
        "mid_grading_roi",
        "recommendation",
    ]
    st.dataframe(
        filtered.select(display_cols),
        width="stretch",
        hide_index=True,
        column_config={
            "ungraded_price": st.column_config.NumberColumn("Raw $", format="$%.2f"),
            "min_graded_price": st.column_config.NumberColumn("Min Slab $", format="$%.2f"),
            "mid_graded_price": st.column_config.NumberColumn("Mid Slab $", format="$%.2f"),
            "max_graded_price": st.column_config.NumberColumn("Max Slab $", format="$%.2f"),
            "mid_cost": st.column_config.NumberColumn("Mid Cost $", format="$%.2f"),
            "min_net_profit": st.column_config.NumberColumn("Min P/L", format="$%.2f"),
            "mid_net_profit": st.column_config.NumberColumn("Mid P/L", format="$%.2f"),
            "max_net_profit": st.column_config.NumberColumn("Max P/L", format="$%.2f"),
            "mid_grading_roi": st.column_config.NumberColumn("Mid ROI", format="%.2f"),
        },
    )

    csv_export = filtered.drop("graded_prices_json").write_csv()
    st.download_button(
        "Download Grading Report CSV",
        data=csv_export,
        file_name="pkmn_grading_recommendations.csv",
        mime="text/csv",
    )

    # Row inspector with multi-grader comparison
    st.divider()
    st.subheader("Card Inspector & Grader Comparison")
    records = filtered.to_dicts()
    if not records:
        return

    labels = [
        f"{r['name']} ({r['card_number']} — {r['set_name']}, {r['condition']} x{r['quantity']})"
        for r in records
    ]
    selected_idx = st.selectbox("Inspect card", range(len(records)), format_func=lambda i: labels[i])
    chosen = records[selected_idx]

    st.caption(f"Verdict: **{chosen['recommendation']}** — {chosen['reason']}")
    graded_map = _parse_graded_json(chosen["graded_prices_json"])
    tiers_by_grader = {
        g.code: db.get_grading_tiers(g.code)
        for g in db.list_graders()
        if db.get_grading_tiers(g.code)
    }
    comp = compare_graders(
        condition=Condition.from_str(chosen["condition"]),
        ungraded_price=chosen["ungraded_price"],
        graded_prices_by_grader=graded_map,
        tiers_by_grader=tiers_by_grader,
        settings=settings,
        quantity=int(chosen["quantity"]),
    )

    comp_rows = [
        {
            "Grader": code,
            "Min Grade": ev.min_outcome.grade,
            "Min Price": ev.min_outcome.graded_price,
            "Min P/L": ev.min_outcome.net_profit,
            "Mid Grade": ev.mid_outcome.grade,
            "Mid Price": ev.mid_outcome.graded_price,
            "Mid Tier": ev.mid_outcome.tier_name,
            "Mid Cost": ev.mid_outcome.total_grading_cost,
            "Mid P/L": ev.mid_outcome.net_profit,
            "Max Grade": ev.max_outcome.grade,
            "Max Price": ev.max_outcome.graded_price,
            "Max P/L": ev.max_outcome.net_profit,
            "Verdict": ev.recommendation.value,
        }
        for code, ev in comp.items()
    ]
    st.dataframe(comp_rows, width="stretch", hide_index=True)


def _render_slabbed_tab(report: AnalysisReport) -> None:
    s = report.summary
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Slabbed Cards", f"{s['slabbed_total_qty']}", f"{s['slabbed_holdings']} rows")
    c2.metric("Est. Slabbed Value", _fmt_money(s["total_slabbed_value"]))
    c3.metric("Live Raw Equivalent", _fmt_money(s["total_slabbed_raw"]))
    c4.metric("Total Slab Premium", _fmt_money(s["total_slabbed_premium"]))

    df = report.slabbed_df
    if df.is_empty():
        st.info("No already-slabbed cards (`Slabbed = Yes`) in the active sheet.")
        return

    display_cols = [
        "card_number",
        "name",
        "set_name",
        "variant",
        "language",
        "quantity",
        "existing_grade",
        "grader",
        "estimated_slab_value",
        "is_interpolated",
        "ungraded_price",
        "slab_premium",
        "total_slab_value",
    ]
    st.dataframe(
        df.select(display_cols),
        width="stretch",
        hide_index=True,
        column_config={
            "existing_grade": st.column_config.NumberColumn("Grade", format="%.1f"),
            "estimated_slab_value": st.column_config.NumberColumn("Est. Slab $", format="$%.2f"),
            "ungraded_price": st.column_config.NumberColumn("Raw $", format="$%.2f"),
            "slab_premium": st.column_config.NumberColumn("Premium $", format="$%.2f"),
            "total_slab_value": st.column_config.NumberColumn("Total $", format="$%.2f"),
        },
    )

    st.download_button(
        "Download Slabbed Portfolio CSV",
        data=df.drop("graded_prices_json").write_csv(),
        file_name="pkmn_slabbed_portfolio.csv",
        mime="text/csv",
    )


def _render_review_tab(
    report: AnalysisReport,
    db: Database,
    provider_code: str,
    api_key: str | None,
    source_sheet: str | None,
) -> None:
    df = report.review_df
    if df.is_empty():
        st.success("All cards in this sheet have confident matches and pricing data.")
        return

    st.dataframe(df, width="stretch", hide_index=True)

    st.divider()
    st.subheader("Resolve & Lock Card Match or Manual Prices")

    catalog_by_id = {
        c.card_id: c for c in db.list_catalog_cards(owner_id=1, source_sheet=source_sheet)
    }
    review_rows = df.to_dicts()
    labels = [
        f"#{r['card_id']} — {r['name']} ({r['card_number']}, {r['set_name']}) [{r['review_reason']}]"
        for r in review_rows
    ]
    idx = st.selectbox("Select card to resolve", range(len(review_rows)), format_func=lambda i: labels[i])
    selected_row = review_rows[idx]
    card_id = int(selected_row["card_id"])
    card = catalog_by_id[card_id]

    col_search, col_manual = st.columns(2)

    with col_search:
        st.markdown("#### 1. Search Provider & Lock Match")
        custom_query_name = st.text_input(
            "Override search name (optional)",
            value=card.name,
            key=f"qname_{card_id}",
        )
        custom_query_num = st.text_input(
            "Override local number (optional)",
            value=card.local_number,
            key=f"qnum_{card_id}",
        )
        if st.button("Search Provider", key=f"search_btn_{card_id}"):
            provider = get_provider(provider_code, api_key=api_key)
            search_card = card.model_copy(
                update={"name": custom_query_name.strip(), "local_number": custom_query_num.strip()}
            )

            async def _do_search() -> list[Any]:
                try:
                    cands = await provider.search_card(search_card)
                    db.increment_api_usage(provider.code, count=provider.credits_per_call)
                    return rank_candidates(search_card, cands)
                finally:
                    await provider.aclose()

            try:
                st.session_state[f"cands_{card_id}"] = asyncio.run(_do_search())
            except ProviderError as exc:
                st.error(str(exc))

        scored_cands = st.session_state.get(f"cands_{card_id}", [])
        if scored_cands:
            cand_labels = [
                f"{sc.candidate.name} | {sc.candidate.set_name} #{sc.candidate.card_number} "
                f"({sc.candidate.variant}, {sc.candidate.language}) — {sc.confidence:.1f}%"
                for sc in scored_cands
            ]
            pick = st.selectbox(
                "Candidate matches",
                range(len(scored_cands)),
                format_func=lambda i: cand_labels[i],
                key=f"pick_{card_id}",
            )
            if st.button("Lock Selected Match", type="primary", key=f"lock_{card_id}"):
                chosen_sc = scored_cands[pick]
                db.set_card_match(
                    card_id,
                    provider=chosen_sc.candidate.provider,
                    provider_card_id=chosen_sc.candidate.provider_card_id,
                    confidence=chosen_sc.confidence,
                    locked=True,
                )
                if chosen_sc.candidate.embedded_quote is not None:
                    db.save_price_quote(card_id, chosen_sc.candidate.embedded_quote)
                st.success(f"Locked match to {chosen_sc.candidate.name} and saved price quote.")
                st.rerun()

    with col_manual:
        st.markdown("#### 2. Manual Price Override")
        with st.form(f"manual_price_{card_id}"):
            manual_grader = st.selectbox("Grader", ["PSA", "CGC", "BGS"], key=f"mg_{card_id}")
            raw_price = st.number_input("Ungraded / Raw ($)", min_value=0.0, value=0.0, step=1.0)
            g_cols = st.columns(3)
            g8 = g_cols[0].number_input("Grade 8 ($)", min_value=0.0, value=0.0, step=1.0)
            g9 = g_cols[1].number_input("Grade 9 ($)", min_value=0.0, value=0.0, step=1.0)
            g10 = g_cols[2].number_input("Grade 10 ($)", min_value=0.0, value=0.0, step=1.0)
            if st.form_submit_button("Save Manual Override"):
                grade_map: dict[str, float] = {}
                if g8 > 0:
                    grade_map["8"] = float(g8)
                if g9 > 0:
                    grade_map["9"] = float(g9)
                if g10 > 0:
                    grade_map["10"] = float(g10)
                save_manual_price_override(
                    db,
                    card_id,
                    ungraded_price=float(raw_price) if raw_price > 0 else None,
                    graded_prices={manual_grader: grade_map} if grade_map else {},
                )
                st.success(f"Saved locked manual price override for {card.name}.")
                st.rerun()


def run_app() -> None:
    st.set_page_config(page_title="Pokémon Grading Profitability Analyzer", layout="wide")
    st.title("Pokémon Card Grading Profitability Analyzer")

    db_path = Path(os.getenv("PKMN_DB_PATH", str(DEFAULT_DB_PATH)))
    db = Database(db_path)
    db.init_db()

    # --- Sidebar Controls ---
    with st.sidebar:
        st.header("1. Inventory CSV")
        uploaded = st.file_uploader("Upload self-graded CSV", type=["csv"])
        use_sample = st.checkbox(
            "Load sample `pkmn_slabs_box_sheet.csv`",
            value=uploaded is None and SAMPLE_CSV_PATH.exists(),
        )

        st.header("2. Pricing Provider")
        provider_code = st.selectbox(
            "Provider",
            options=["mock", "pokemon_price_tracker"],
            format_func=lambda c: (
                "Mock Provider (Offline Demo)"
                if c == "mock"
                else "PokemonPriceTracker (Free 100/day)"
            ),
        )
        default_key = os.getenv("PPT_API_KEY", "") if provider_code == "pokemon_price_tracker" else ""
        api_key = (
            st.text_input("PPT API Key", value=default_key, type="password")
            if provider_code == "pokemon_price_tracker"
            else None
        )
        ttl_hours = float(st.number_input("Cache TTL (hours)", min_value=0.0, value=24.0, step=1.0))
        force_refresh = st.checkbox("Force refresh (bypass cache)", value=False)
        used_today = db.get_api_usage(provider_code)
        st.caption(f"API credits logged today ({provider_code}): **{used_today}**")

        st.header("3. Grader & Economics")
        grader_code = st.selectbox("Grader", options=["PSA", "CGC", "BGS", "BEST"])
        shipping = float(st.number_input("Shipping per card ($)", min_value=0.0, value=5.0, step=0.5))
        fee_pct_display = float(
            st.number_input("Marketplace selling fee (%)", min_value=0.0, max_value=50.0, value=0.0)
        )
        include_membership = st.checkbox("Include membership tiers (e.g. PSA Bulk)", value=False)
        include_bulk = st.checkbox("Include bulk min-card tiers", value=True)

        with st.expander("Recommendation Thresholds"):
            strong_mid = float(st.number_input("Strong Grade min Mid P/L ($)", value=25.0, step=5.0))
            strong_loss = float(
                st.number_input("Strong Grade max Min Loss ($)", value=-15.0, step=5.0)
            )
            spec_max = float(st.number_input("Speculative min Max P/L ($)", value=40.0, step=5.0))

        with st.expander("Admin: Edit Live Grading Tiers (SQLite)"):
            _render_admin_tier_editor(db, grader_code)

    settings = GradingSettings(
        shipping_per_card=shipping,
        marketplace_fee_pct=fee_pct_display / 100.0,
        include_membership_tiers=include_membership,
        include_bulk_tiers=include_bulk,
        strong_grade_min_mid_profit=strong_mid,
        strong_grade_max_min_loss=strong_loss,
        speculative_min_max_profit=spec_max,
    )

    csv_source: Path | bytes | None = None
    sheet_name: str | None = None
    if uploaded is not None:
        csv_source = uploaded.getvalue()
        sheet_name = uploaded.name
    elif use_sample and SAMPLE_CSV_PATH.exists():
        csv_source = SAMPLE_CSV_PATH
        sheet_name = SAMPLE_CSV_PATH.name

    if csv_source is None or sheet_name is None:
        st.info("Upload a CSV in the sidebar (or enable the sample sheet) to begin.")
        return

    # --- Pre-Analysis Ambiguity Gate ---
    try:
        preview = ingest_csv(csv_source, source_sheet=sheet_name)
    except ValueError as exc:
        st.error(f"CSV validation failed: {exc}")
        return

    resolutions: dict[int, dict[Condition | str, int]] | None = None
    if preview.has_ambiguities:
        resolutions = _render_ambiguity_gate(preview, sheet_name)
        if resolutions is None:
            st.stop()

    # Sync prices button (or auto-sync first time a sheet is loaded with MockProvider)
    auto_sync_key = f"synced_{sheet_name}_{provider_code}"
    should_sync = st.button("Sync Prices & Analyze", type="primary") or (
        provider_code == "mock" and not st.session_state.get(auto_sync_key, False)
    )

    if should_sync:
        provider = get_provider(provider_code, api_key=api_key)

        async def _sync() -> AnalysisReport | None:
            try:
                _, rep = await sync_and_analyze_csv(
                    csv_source,
                    db,
                    provider,
                    source_sheet=sheet_name,
                    grader=grader_code,
                    settings=settings,
                    resolutions=resolutions,
                    force_refresh=force_refresh,
                    price_ttl_hours=ttl_hours,
                )
                return rep
            finally:
                await provider.aclose()

        with st.spinner(f"Syncing prices via {provider.display_name}..."):
            try:
                asyncio.run(_sync())
                st.session_state[auto_sync_key] = True
            except ProviderError as exc:
                st.error(f"Pricing provider error: {exc}")

    # Always run fast local Polars analysis from SQLite (0 API calls when tweaking fees/grader!)
    inv_df = db.load_inventory_df(owner_id=1, source_sheet=sheet_name)
    if inv_df.is_empty():
        st.info("Click **Sync Prices & Analyze** above to ingest this sheet and fetch market prices.")
        return

    report = analyze_inventory(
        db,
        owner_id=1,
        source_sheet=sheet_name,
        grader=grader_code,
        settings=settings,
    )

    tab1, tab2, tab3 = st.tabs(
        [
            f"Grading Recommendations ({report.summary['ungraded_holdings']})",
            f"Slabbed Portfolio ({report.summary['slabbed_holdings']})",
            f"Match Review & Overrides ({report.summary['review_cards_count']})",
        ]
    )
    with tab1:
        _render_recommendations_tab(report, db, settings)
    with tab2:
        _render_slabbed_tab(report)
    with tab3:
        _render_review_tab(report, db, provider_code, api_key, sheet_name)


if __name__ == "__main__":
    run_app()
