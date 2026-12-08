"""Core Pydantic data models for Pokémon card ingestion, storage, and pricing."""

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class Condition(StrEnum):
    """Self-graded card condition scale."""

    EXCELLENT = "Excellent"
    GOOD = "Good"
    MID = "Mid"
    POOR = "Poor"
    DAMAGED = "Damaged"

    @classmethod
    def from_str(cls, raw: str) -> Condition:
        cleaned = raw.strip().lower()
        for member in cls:
            if member.value.lower() == cleaned:
                return member
        valid = ", ".join(m.value for m in cls)
        raise ValueError(f"Invalid condition {raw!r}. Expected one of: {valid}")


class Grader(StrEnum):
    """Supported professional grading companies."""

    PSA = "PSA"
    CGC = "CGC"
    BGS = "BGS"


class ParsedCardNumber(BaseModel):
    """Structured representation of a card's printed `No.` field."""

    card_number: str
    local_number: str
    printed_total: str | None = None


class NormalizedInventoryRow(BaseModel):
    """A single normalized inventory holding: one `(card, condition/grade)` entry."""

    source_row_id: int = Field(..., ge=1, description="1-based data row index from the source CSV.")
    card_number: str = Field(..., min_length=1)
    local_number: str = Field(..., min_length=1)
    printed_total: str | None = None
    name: str = Field(..., min_length=1)
    set_name: str = Field(..., min_length=1)
    variant: str = Field(..., min_length=1)
    language: str = Field(..., min_length=2)
    quantity: int = Field(..., ge=1)
    is_slabbed: bool
    existing_grade: float | None = None
    condition: Condition
    source_sheet: str | None = None

    @field_validator("language")
    @classmethod
    def _upper_language(cls, value: str) -> str:
        return value.strip().upper()


class AmbiguousConditionRow(BaseModel):
    """A CSV row whose multi-condition labels do not unambiguously match `quantity`."""

    source_row_id: int = Field(..., ge=1)
    card_number: str
    local_number: str
    printed_total: str | None = None
    name: str
    set_name: str
    variant: str
    language: str
    quantity: int = Field(..., ge=1)
    raw_condition: str
    candidate_conditions: list[Condition]
    is_slabbed: bool
    existing_grade: float | None = None
    source_sheet: str | None = None

    def resolve(self, counts: dict[Condition | str, int]) -> list[NormalizedInventoryRow]:
        """Resolve ambiguity using user-supplied counts per condition.

        Validates that all counts are non-negative and sum to ``self.quantity``.
        """
        normalized_counts: dict[Condition, int] = {}
        for cond_key, qty in counts.items():
            cond = cond_key if isinstance(cond_key, Condition) else Condition.from_str(cond_key)
            if qty < 0:
                raise ValueError(f"Quantity for condition {cond.value} cannot be negative ({qty}).")
            if qty > 0:
                normalized_counts[cond] = normalized_counts.get(cond, 0) + qty

        total = sum(normalized_counts.values())
        if total != self.quantity:
            raise ValueError(
                f"Row {self.source_row_id} ({self.name}): resolved condition quantities sum to "
                f"{total}, expected {self.quantity}."
            )

        return [
            NormalizedInventoryRow(
                source_row_id=self.source_row_id,
                card_number=self.card_number,
                local_number=self.local_number,
                printed_total=self.printed_total,
                name=self.name,
                set_name=self.set_name,
                variant=self.variant,
                language=self.language,
                quantity=qty,
                is_slabbed=self.is_slabbed,
                existing_grade=self.existing_grade,
                condition=cond,
                source_sheet=self.source_sheet,
            )
            for cond, qty in normalized_counts.items()
        ]


class IngestResult(BaseModel):
    """Result of ingesting a CSV sheet before or after resolving ambiguities."""

    rows: list[NormalizedInventoryRow]
    ambiguous_rows: list[AmbiguousConditionRow] = Field(default_factory=list)
    total_input_rows: int = Field(..., ge=0)

    @property
    def has_ambiguities(self) -> bool:
        return len(self.ambiguous_rows) > 0

    def resolve_ambiguities(
        self, resolutions: dict[int, dict[Condition | str, int]]
    ) -> list[NormalizedInventoryRow]:
        """Apply user resolutions keyed by ``source_row_id`` and return all normalized rows."""
        resolved: list[NormalizedInventoryRow] = list(self.rows)
        for amb in self.ambiguous_rows:
            if amb.source_row_id not in resolutions:
                raise ValueError(
                    f"Missing resolution for ambiguous row {amb.source_row_id} "
                    f"({amb.name}, qty={amb.quantity}, condition={amb.raw_condition!r})."
                )
            resolved.extend(amb.resolve(resolutions[amb.source_row_id]))

        resolved.sort(key=lambda r: (r.source_row_id, r.condition.value))
        return resolved


class PriceQuote(BaseModel):
    """Normalized market price snapshot for a card from a pricing provider."""

    provider: str = Field(..., min_length=1)
    ungraded_price: float | None = None
    graded_prices: dict[str, dict[str, float]] = Field(default_factory=dict)
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class Recommendation(StrEnum):
    """Grading recommendation verdict for an ungraded card."""

    STRONG_GRADE = "Strong Grade"
    SPECULATIVE = "Speculative"
    KEEP_RAW = "Keep Raw"
    NEEDS_REVIEW = "Needs Review"


class GraderInfo(BaseModel):
    """Metadata for a grading company stored in the ``graders`` lookup table."""

    id: int | None = None
    code: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    default_shipping_per_card: float = Field(default=5.0, ge=0.0)

    @field_validator("code")
    @classmethod
    def _upper_code(cls, value: str) -> str:
        return value.strip().upper()


class GradingTier(BaseModel):
    """A grading company service tier with declared-value cap and fee."""

    id: int | None = None
    grader: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    fee: float = Field(..., ge=0.0)
    fee_pct_fmv: float = Field(default=0.0, ge=0.0, lt=1.0)
    max_declared_value: float | None = Field(default=None, gt=0.0)
    min_cards: int = Field(default=1, ge=1)
    requires_membership: bool = False
    turnaround_days: str | None = None
    is_jumbo: bool = False
    enabled: bool = True

    @field_validator("grader")
    @classmethod
    def _upper_grader(cls, value: str) -> str:
        return value.strip().upper()

    def effective_fee(self, declared_value: float) -> float:
        """Total tier fee including any percentage-of-FMV surcharge (e.g., CGC Unlimited Value)."""
        return round(self.fee + (declared_value * self.fee_pct_fmv), 2)


class GradingSettings(BaseModel):
    """Runtime assumptions and thresholds for grading profitability calculations."""

    shipping_per_card: float = Field(default=5.0, ge=0.0)
    marketplace_fee_pct: float = Field(default=0.0, ge=0.0, lt=1.0)
    include_membership_tiers: bool = False
    include_bulk_tiers: bool = True
    strong_grade_min_mid_profit: float = 25.0
    strong_grade_max_min_loss: float = -15.0
    speculative_min_max_profit: float = 40.0


class GradeOutcome(BaseModel):
    """Projected economics for a single target grade (Min, Mid, or Max)."""

    grade: int = Field(..., ge=1, le=10)
    graded_price: float | None = None
    tier_name: str | None = None
    tier_fee: float | None = None
    shipping_cost: float = 0.0
    total_grading_cost: float | None = None
    net_profit: float | None = None
    grading_roi: float | None = None
    total_capital_roi: float | None = None


class GradingEvaluation(BaseModel):
    """Full Min / Mid / Max grading evaluation and verdict for an ungraded holding."""

    grader: str
    condition: Condition
    grade_range: tuple[int, int, int]
    ungraded_price: float | None
    min_outcome: GradeOutcome
    mid_outcome: GradeOutcome
    max_outcome: GradeOutcome
    recommendation: Recommendation
    reason: str
    quantity: int = Field(default=1, ge=1)
    total_mid_net_profit: float | None = None


class SlabValuation(BaseModel):
    """Current market valuation for an already-slabbed card holding."""

    grader: str
    existing_grade: float = Field(..., ge=1.0, le=10.0)
    estimated_slab_value: float | None = None
    is_interpolated: bool = False
    ungraded_price: float | None = None
    slab_premium: float | None = None
    quantity: int = Field(default=1, ge=1)
    total_slab_value: float | None = None


class MatchStatus(StrEnum):
    """Resolution status when matching a local card against a pricing provider."""

    MATCHED = "Matched"
    LOCKED = "Locked"
    NEEDS_REVIEW = "Needs Review"
    UNMATCHED = "Unmatched"


class CardCatalogRecord(BaseModel):
    """A unique card from the SQLite ``cards`` catalog joined with lookup metadata."""

    card_id: int
    card_number: str
    local_number: str
    printed_total: str | None = None
    name: str
    set_id: int
    set_name: str
    canonical_set_name: str | None = None
    variant: str
    language_code: str
    language_name: str
    matched_provider: str | None = None
    provider_card_id: str | None = None
    match_confidence: float | None = None
    match_locked: bool = False


class CardMatchCandidate(BaseModel):
    """A candidate catalog entry returned by a pricing provider search."""

    provider: str
    provider_card_id: str
    name: str
    set_name: str
    card_number: str = ""
    variant: str = ""
    language: str = "EN"
    embedded_quote: PriceQuote | None = None


class ScoredCandidate(BaseModel):
    """A provider candidate paired with its fuzzy match confidence score."""

    candidate: CardMatchCandidate
    confidence: float = Field(..., ge=0.0, le=100.0)


class MatchResult(BaseModel):
    """Outcome of matching and refreshing prices for a single catalog card."""

    card_id: int
    status: MatchStatus
    confidence: float = 0.0
    matched_candidate: CardMatchCandidate | None = None
    candidates: list[ScoredCandidate] = Field(default_factory=list)
    quote: PriceQuote | None = None
    used_cache: bool = False
