"""Command-line interface for analyzing Pokémon card CSVs, syncing tiers, and launching the UI."""

import argparse
import asyncio
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from dotenv import load_dotenv

from pkmn.analyzer import AnalysisReport, sync_and_analyze_csv
from pkmn.db import DEFAULT_DB_PATH, Database
from pkmn.ingest import ingest_csv
from pkmn.models import AmbiguousConditionRow, Condition, GradingSettings
from pkmn.providers import get_provider


def _fmt_money(value: float | None) -> str:
    if value is None:
        return "N/A"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _prompt_resolutions(
    ambiguous_rows: Sequence[AmbiguousConditionRow],
) -> dict[int, dict[Condition | str, int]]:
    resolutions: dict[int, dict[Condition | str, int]] = {}
    print("\nAmbiguous multi-condition rows detected. Please assign counts per condition:")
    for amb in ambiguous_rows:
        print(
            f"\nRow {amb.source_row_id}: {amb.name} ({amb.set_name} #{amb.card_number}) "
            f"— Quantity={amb.quantity}, Raw Condition='{amb.raw_condition}'"
        )
        while True:
            counts: dict[Condition | str, int] = {}
            for cond in amb.candidate_conditions:
                raw_val = input(f"  How many {cond.value}? ").strip()
                try:
                    qty = int(raw_val)
                except ValueError:
                    print("  Please enter a non-negative integer.")
                    break
                if qty < 0:
                    print("  Count cannot be negative.")
                    break
                counts[cond] = qty
            else:
                if sum(counts.values()) == amb.quantity:
                    resolutions[amb.source_row_id] = counts
                    break
                print(
                    f"  Counts sum to {sum(counts.values())}, expected {amb.quantity}. Try again."
                )
    return resolutions


def _print_report(report: AnalysisReport, *, grader: str, provider_code: str) -> None:
    s = report.summary
    print("\n=== Pokémon Grading Analysis Summary ===")
    print(f"Grader: {grader.upper()} | Provider: {provider_code}")
    print(
        f"Ungraded Holdings: {s['ungraded_holdings']} rows ({s['ungraded_total_qty']} cards) | "
        f"Total Raw Value: {_fmt_money(s['total_raw_value'])}"
    )
    print(
        f"Verdicts: Strong Grade={s['strong_grade_count']} | "
        f"Speculative={s['speculative_count']} | "
        f"Keep Raw={s['keep_raw_count']} | "
        f"Needs Review={s['needs_review_count']}"
    )
    print(
        f"Strong Grade Est. Cost: {_fmt_money(s['recommended_grading_cost'])} | "
        f"Est. Mid-Grade Net Profit: {_fmt_money(s['recommended_mid_net_profit'])}"
    )

    if not report.ungraded_df.is_empty():
        print("\n--- Ungraded Grading Candidates (sorted by Mid-Grade Profit) ---")
        header = (
            f"{'Card':<26} {'Cond':<9} {'Raw':>9} "
            f"{'Min P/L':>10} {'Mid P/L':>10} {'Max P/L':>10} {'Verdict':<13}"
        )
        print(header)
        print("-" * len(header))
        for rec in report.ungraded_df.iter_rows(named=True):
            label = f"{rec['name']} ({rec['card_number']})"[:26]
            print(
                f"{label:<26} {rec['condition']:<9} "
                f"{_fmt_money(rec['ungraded_price']):>9} "
                f"{_fmt_money(rec['min_net_profit']):>10} "
                f"{_fmt_money(rec['mid_net_profit']):>10} "
                f"{_fmt_money(rec['max_net_profit']):>10} "
                f"{rec['recommendation']:<13}"
            )

    if not report.slabbed_df.is_empty():
        print(
            f"\n--- Slabbed Portfolio ({s['slabbed_total_qty']} cards | "
            f"Est. Value: {_fmt_money(s['total_slabbed_value'])}) ---"
        )
        for rec in report.slabbed_df.iter_rows(named=True):
            interp = " (est.)" if rec["is_interpolated"] else ""
            print(
                f"  {rec['name']} ({rec['card_number']}) — Grade {rec['existing_grade']:g}: "
                f"{_fmt_money(rec['estimated_slab_value'])}{interp} "
                f"(Raw: {_fmt_money(rec['ungraded_price'])})"
            )

    if s["review_cards_count"] > 0:
        print(
            f"\nReview Queue: {s['review_cards_count']} card(s) missing match or price comps. "
            "Run `uv run pkmn ui` to resolve and lock matches."
        )


def _cmd_analyze(args: argparse.Namespace) -> int:
    csv_path = Path(args.csv_path)
    if not csv_path.exists():
        print(f"Error: CSV file not found: {csv_path}", file=sys.stderr)
        return 1

    db = Database(args.db)
    db.init_db()

    # Check ambiguities upfront so CLI can pause interactively or fail fast
    preview = ingest_csv(csv_path)
    resolutions: dict[int, dict[Condition | str, int]] | None = None
    if preview.has_ambiguities:
        if args.non_interactive:
            print(
                f"Error: {len(preview.ambiguous_rows)} ambiguous multi-condition row(s) found "
                "(re-run without --non-interactive or fix the CSV):",
                file=sys.stderr,
            )
            for amb in preview.ambiguous_rows:
                print(
                    f"  Row {amb.source_row_id}: {amb.name} (qty={amb.quantity}, "
                    f"condition={amb.raw_condition!r})",
                    file=sys.stderr,
                )
            return 2
        resolutions = _prompt_resolutions(preview.ambiguous_rows)

    settings = GradingSettings(
        shipping_per_card=args.shipping,
        marketplace_fee_pct=args.fee_pct,
        include_membership_tiers=args.membership,
        include_bulk_tiers=not args.no_bulk,
    )
    provider = get_provider(args.provider, api_key=args.api_key)

    async def _run() -> AnalysisReport | None:
        try:
            _, rep = await sync_and_analyze_csv(
                csv_path,
                db,
                provider,
                grader=args.grader,
                settings=settings,
                resolutions=resolutions,
                force_refresh=args.force_refresh,
                price_ttl_hours=args.ttl_hours,
            )
            return rep
        finally:
            await provider.aclose()

    report = asyncio.run(_run())
    assert report is not None

    _print_report(report, grader=args.grader, provider_code=provider.code)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        report.ungraded_df.drop("graded_prices_json").write_csv(out_path)
        print(f"\nExported ungraded grading report to {out_path}")

    if args.slabbed_out:
        slab_path = Path(args.slabbed_out)
        slab_path.parent.mkdir(parents=True, exist_ok=True)
        report.slabbed_df.drop("graded_prices_json").write_csv(slab_path)
        print(f"Exported slabbed portfolio to {slab_path}")

    return 0


def _cmd_sync_tiers(args: argparse.Namespace) -> int:
    db = Database(args.db)
    db.init_db()
    written = db.seed_grading_tiers(args.config, overwrite=args.overwrite)
    mode = "overwrote/upserted" if args.overwrite else "inserted missing"
    print(f"Synced grading tiers into {db.db_path} ({mode}: {written} tier rows).")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    app_path = Path(__file__).resolve().parent / "ui" / "app.py"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(app_path),
        "--server.port",
        str(args.port),
    ]
    return subprocess.call(cmd)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pkmn",
        description="Pokémon card grading profitability analyzer.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    analyze = sub.add_parser("analyze", help="Ingest a CSV, fetch/cache prices, and analyze ROI.")
    analyze.add_argument("csv_path", help="Path to inventory CSV file.")
    analyze.add_argument(
        "--grader",
        default="PSA",
        help="Grader code (PSA, CGC, BGS, or BEST to pick highest mid-grade profit). Default: PSA.",
    )
    analyze.add_argument(
        "--provider",
        default="mock",
        help="Pricing provider code (mock, pokemon_price_tracker, ...). Default: mock.",
    )
    analyze.add_argument("--api-key", default=None, help="Optional API key override.")
    analyze.add_argument(
        "--db",
        default=os.getenv("PKMN_DB_PATH", str(DEFAULT_DB_PATH)),
        help="Path to SQLite database. Default: data/pkmn.db.",
    )
    analyze.add_argument("--out", default=None, help="Optional CSV export path for ungraded report.")
    analyze.add_argument(
        "--slabbed-out", default=None, help="Optional CSV export path for slabbed portfolio."
    )
    analyze.add_argument("--shipping", type=float, default=5.0, help="Shipping per card ($).")
    analyze.add_argument(
        "--fee-pct",
        type=float,
        default=0.0,
        help="Optional marketplace selling fee fraction (e.g. 0.1325 for 13.25%%).",
    )
    analyze.add_argument(
        "--membership", action="store_true", help="Include membership-only tiers (e.g. PSA Bulk)."
    )
    analyze.add_argument(
        "--no-bulk", action="store_true", help="Exclude tiers with card minimums > 1."
    )
    analyze.add_argument(
        "--ttl-hours",
        type=float,
        default=float(os.getenv("PKMN_PRICE_TTL_HOURS", "24")),
        help="SQLite price cache TTL in hours. Default: 24.",
    )
    analyze.add_argument(
        "--force-refresh", action="store_true", help="Bypass TTL cache and refresh prices."
    )
    analyze.add_argument(
        "--non-interactive",
        action="store_true",
        help="Fail with exit code 2 instead of prompting on ambiguous multi-condition rows.",
    )
    analyze.set_defaults(func=_cmd_analyze)

    tiers = sub.add_parser(
        "sync-tiers", help="Seed or reset SQLite grading tiers from config/grading_tiers.toml."
    )
    tiers.add_argument(
        "--db",
        default=os.getenv("PKMN_DB_PATH", str(DEFAULT_DB_PATH)),
        help="Path to SQLite database.",
    )
    tiers.add_argument("--config", default=None, help="Optional path to grading_tiers.toml.")
    tiers.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing SQLite tier fees with TOML seed values.",
    )
    tiers.set_defaults(func=_cmd_sync_tiers)

    ui = sub.add_parser("ui", help="Launch the local Streamlit web app.")
    ui.add_argument("--port", type=int, default=8501, help="Port for Streamlit server.")
    ui.set_defaults(func=_cmd_ui)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
