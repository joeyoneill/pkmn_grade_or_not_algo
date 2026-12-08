"""Polars-based CSV ingestion, cleaning, multi-condition normalization, and DB sync."""

import io
from collections import Counter
from pathlib import Path
from typing import BinaryIO

import polars as pl

from pkmn.db import Database
from pkmn.models import (
    AmbiguousConditionRow,
    Condition,
    IngestResult,
    NormalizedInventoryRow,
    ParsedCardNumber,
)

REQUIRED_COLUMNS: tuple[str, ...] = (
    "No.",
    "Name",
    "Set",
    "Variant",
    "Language",
    "Quantity",
    "Slabbed",
    "Grade",
    "Condition",
)

_STRING_COLUMNS: tuple[str, ...] = (
    "No.",
    "Name",
    "Set",
    "Variant",
    "Language",
    "Slabbed",
    "Condition",
)


def parse_card_number(raw: str) -> ParsedCardNumber:
    """Parse a raw ``No.`` string into ``(card_number, local_number, printed_total)``.

    Examples:
        - ``"103/110"`` -> ``("103/110", "103", "110")``
        - ``"H7/H32 "`` -> ``("H7/H32", "H7", "H32")``
        - ``"15/"``     -> ``("15", "15", None)``
        - ``"157/"``    -> ``("157", "157", None)``
        - ``"SWSH144"`` -> ``("SWSH144", "SWSH144", None)``
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Card number (`No.`) cannot be empty.")

    if "/" in cleaned:
        left, right = cleaned.split("/", 1)
        left = left.strip()
        right = right.strip()
        if not left:
            raise ValueError(f"Card number {raw!r} is missing its local number before '/'.")
        if not right:
            return ParsedCardNumber(card_number=left, local_number=left, printed_total=None)
        return ParsedCardNumber(
            card_number=f"{left}/{right}",
            local_number=left,
            printed_total=right,
        )

    return ParsedCardNumber(card_number=cleaned, local_number=cleaned, printed_total=None)


def _parse_bool(raw: str, *, row_id: int) -> bool:
    cleaned = raw.strip().lower()
    if cleaned in {"yes", "true", "1", "y"}:
        return True
    if cleaned in {"no", "false", "0", "n"}:
        return False
    raise ValueError(f"Row {row_id}: invalid Slabbed value {raw!r} (expected Yes/No).")


def parse_condition_tokens(raw_condition: str) -> list[Condition]:
    """Split a slash-delimited condition cell into validated ``Condition`` labels."""
    parts = [part.strip() for part in raw_condition.split("/") if part.strip()]
    if not parts:
        raise ValueError("Condition cannot be empty.")
    return [Condition.from_str(part) for part in parts]


def _read_raw_csv(source: str | Path | bytes | BinaryIO) -> pl.DataFrame:
    schema_overrides = {
        "No.": pl.String,
        "Name": pl.String,
        "Set": pl.String,
        "Variant": pl.String,
        "Language": pl.String,
        "Quantity": pl.String,
        "Slabbed": pl.String,
        "Grade": pl.String,
        "Condition": pl.String,
    }
    if isinstance(source, bytes):
        buf: str | Path | BinaryIO = io.BytesIO(source)
    else:
        buf = source

    df = pl.read_csv(buf, schema_overrides=schema_overrides, ignore_errors=False)
    # Strip accidental whitespace from CSV header names
    df = df.rename({col: col.strip() for col in df.columns})

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ValueError(
            f"CSV is missing required columns: {', '.join(missing)}. "
            f"Expected: {', '.join(REQUIRED_COLUMNS)}."
        )

    return df.select(list(REQUIRED_COLUMNS))


def _clean_dataframe(df: pl.DataFrame) -> pl.DataFrame:
    """Clean string columns, attach 1-based ``source_row_id``, and cast numerics."""
    cleaned = df.with_row_index(name="source_row_id", offset=1).with_columns(
        [
            pl.col(col)
            .cast(pl.String)
            .str.strip_chars()
            .str.replace_all(r"\s+", " ")
            .alias(col)
            for col in _STRING_COLUMNS
        ]
        + [
            pl.col("Quantity").cast(pl.String).str.strip_chars().alias("Quantity"),
            pl.col("Grade").cast(pl.String).str.strip_chars().alias("Grade"),
        ]
    )

    # Drop completely blank rows (e.g., trailing empty lines in spreadsheet exports)
    cleaned = cleaned.filter(
        ~(
            (pl.col("Name").is_null() | (pl.col("Name") == ""))
            & (pl.col("No.").is_null() | (pl.col("No.") == ""))
        )
    )

    return cleaned.with_columns(
        pl.when(pl.col("Quantity").is_null() | (pl.col("Quantity") == ""))
        .then(pl.lit(1))
        .otherwise(pl.col("Quantity").cast(pl.Int64))
        .alias("Quantity"),
        pl.when(pl.col("Grade").is_null() | (pl.col("Grade") == ""))
        .then(pl.lit(None, dtype=pl.Float64))
        .otherwise(pl.col("Grade").cast(pl.Float64))
        .alias("Grade"),
    )


def ingest_csv(
    source: str | Path | bytes | BinaryIO,
    *,
    source_sheet: str | None = None,
) -> IngestResult:
    """Load and normalize a Pokémon inventory CSV using Polars.

    - Selects only the 9 required columns (ignoring extra columns like ``UG Cost (...)``).
    - Parses ``No.`` into ``(card_number, local_number, printed_total)``.
    - Expands slash-separated multi-condition rows (e.g., ``Mid/Good/Good`` with qty 3)
      into flat ``(Card, Condition)`` rows grouped by condition.
    - Collects any ambiguous multi-condition rows (e.g., ``Mid/Good`` with qty 3) into
      ``IngestResult.ambiguous_rows`` so the caller can pause and ask the user.
    """
    sheet_name = source_sheet
    if sheet_name is None and isinstance(source, (str, Path)):
        sheet_name = Path(source).name

    raw_df = _read_raw_csv(source)
    clean_df = _clean_dataframe(raw_df)

    normalized_rows: list[NormalizedInventoryRow] = []
    ambiguous_rows: list[AmbiguousConditionRow] = []

    for rec in clean_df.iter_rows(named=True):
        row_id = int(rec["source_row_id"])
        quantity = int(rec["Quantity"])
        if quantity < 1:
            raise ValueError(f"Row {row_id}: Quantity must be >= 1, got {quantity}.")

        parsed_no = parse_card_number(rec["No."] or "")
        is_slabbed = _parse_bool(rec["Slabbed"] or "", row_id=row_id)
        existing_grade = rec["Grade"]
        raw_condition = rec["Condition"] or ""
        tokens = parse_condition_tokens(raw_condition)

        name = rec["Name"] or ""
        set_name = rec["Set"] or ""
        variant = rec["Variant"] or ""
        language = (rec["Language"] or "").upper()

        if len(tokens) == 1:
            # Single condition applies to all `quantity` copies (e.g., qty=2, Excellent)
            condition_counts: dict[Condition, int] = {tokens[0]: quantity}
        elif len(tokens) == quantity:
            # Slash-separated per-copy list matches quantity (e.g., qty=3, Mid/Good/Good)
            condition_counts = dict(Counter(tokens))
        else:
            # Ambiguous mismatch (e.g., qty=3, Mid/Good) — pause and ask user
            unique_candidates = list(dict.fromkeys(tokens))
            ambiguous_rows.append(
                AmbiguousConditionRow(
                    source_row_id=row_id,
                    card_number=parsed_no.card_number,
                    local_number=parsed_no.local_number,
                    printed_total=parsed_no.printed_total,
                    name=name,
                    set_name=set_name,
                    variant=variant,
                    language=language,
                    quantity=quantity,
                    raw_condition=raw_condition,
                    candidate_conditions=unique_candidates,
                    is_slabbed=is_slabbed,
                    existing_grade=existing_grade,
                    source_sheet=sheet_name,
                )
            )
            continue

        for condition, cond_qty in condition_counts.items():
            normalized_rows.append(
                NormalizedInventoryRow(
                    source_row_id=row_id,
                    card_number=parsed_no.card_number,
                    local_number=parsed_no.local_number,
                    printed_total=parsed_no.printed_total,
                    name=name,
                    set_name=set_name,
                    variant=variant,
                    language=language,
                    quantity=cond_qty,
                    is_slabbed=is_slabbed,
                    existing_grade=existing_grade,
                    condition=condition,
                    source_sheet=sheet_name,
                )
            )

    return IngestResult(
        rows=normalized_rows,
        ambiguous_rows=ambiguous_rows,
        total_input_rows=clean_df.height,
    )


def ingest_csv_to_db(
    source: str | Path | bytes | BinaryIO,
    db: Database,
    *,
    owner_id: int = 1,
    source_sheet: str | None = None,
    resolutions: dict[int, dict[Condition | str, int]] | None = None,
    replace_sheet: bool = True,
) -> tuple[IngestResult, dict[str, int] | None]:
    """Ingest a CSV and sync into SQLite if unambiguous (or once ``resolutions`` are provided).

    Returns ``(ingest_result, None)`` without modifying the database when ambiguous rows
    are detected and ``resolutions`` is not supplied.
    """
    sheet_name = source_sheet
    if sheet_name is None and isinstance(source, (str, Path)):
        sheet_name = Path(source).name

    result = ingest_csv(source, source_sheet=sheet_name)
    if result.has_ambiguities and resolutions is None:
        return result, None

    final_rows = (
        result.resolve_ambiguities(resolutions)
        if result.has_ambiguities and resolutions is not None
        else result.rows
    )
    stats = db.sync_inventory(
        final_rows,
        owner_id=owner_id,
        source_sheet=sheet_name,
        replace_sheet=replace_sheet,
    )
    return result, stats


def rows_to_polars(rows: list[NormalizedInventoryRow]) -> pl.DataFrame:
    """Convert normalized inventory rows into a typed Polars DataFrame."""
    if not rows:
        return pl.DataFrame(
            schema={
                "source_row_id": pl.Int64,
                "card_number": pl.String,
                "local_number": pl.String,
                "printed_total": pl.String,
                "name": pl.String,
                "set_name": pl.String,
                "variant": pl.String,
                "language": pl.String,
                "quantity": pl.Int64,
                "is_slabbed": pl.Boolean,
                "existing_grade": pl.Float64,
                "condition": pl.String,
                "source_sheet": pl.String,
            }
        )
    records = [
        {
            **row.model_dump(),
            "condition": row.condition.value,
        }
        for row in rows
    ]
    return pl.from_dicts(records, infer_schema_length=None).with_columns(
        pl.col("existing_grade").cast(pl.Float64),
        pl.col("printed_total").cast(pl.String),
        pl.col("source_sheet").cast(pl.String),
    )


def split_slabbed(df: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Split a normalized inventory DataFrame into ``(ungraded_df, slabbed_df)``."""
    ungraded = df.filter(~pl.col("is_slabbed"))
    slabbed = df.filter(pl.col("is_slabbed"))
    return ungraded, slabbed
