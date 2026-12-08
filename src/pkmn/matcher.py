"""Card normalization, rapidfuzz scoring, match locking, and TTL-cached price syncing."""

import re
from collections.abc import Sequence

from rapidfuzz import fuzz

from pkmn.db import Database
from pkmn.models import (
    CardCatalogRecord,
    CardMatchCandidate,
    MatchResult,
    MatchStatus,
    ScoredCandidate,
)
from pkmn.providers.base import PriceProvider

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_SET_PREFIX_RE = re.compile(r"^(?:pokemon\s+japanese\s+|pokemon\s+|ex\s+)", re.IGNORECASE)
_FIRST_ED_RE = re.compile(r"\b(?:1st|first)\s+ed(?:ition)?\b", re.IGNORECASE)
_REVERSE_HOLO_RE = re.compile(r"\breverse\s+holo(?:foil)?\b", re.IGNORECASE)

_VARIANT_SYNONYMS: dict[str, str] = {
    "holo": "holofoil",
    "holo rare": "holofoil",
    "holofoil": "holofoil",
    "reverse holo": "reverse holo",
    "reverse holofoil": "reverse holo",
    "full art": "full art",
    "illustration rare": "full art",
    "special illustration rare": "full art",
    "common": "common",
    "uncommon": "common",
    "normal": "common",
}


def normalize_text(raw: str) -> str:
    """Lowercase, strip punctuation, and collapse whitespace."""
    cleaned = _NON_ALNUM_RE.sub(" ", raw.lower())
    return " ".join(cleaned.split())


def normalize_set_name(raw: str) -> str:
    """Strip common CSV/API prefixes (e.g., ``'Pokemon '``, ``'Pokemon Japanese '``, ``'EX '``)."""
    stripped = raw.strip()
    # Apply repeatedly in case multiple prefixes exist (e.g. "Pokemon EX Holon Phantoms")
    while True:
        updated = _SET_PREFIX_RE.sub("", stripped).strip()
        if updated == stripped:
            break
        stripped = updated
    return normalize_text(stripped)


def normalize_local_number(raw: str) -> str:
    """Normalize a card's local number for exact comparison (e.g. ``'025/025'`` -> ``'25'``)."""
    local = raw.split("/", 1)[0].strip().lower()
    if local.isdigit():
        return str(int(local))
    # Handle leading zeros before digits in prefixed numbers if needed while keeping H7, SWSH144
    return local


def normalize_variant(raw: str) -> str:
    """Normalize finish/variant labels into canonical groups."""
    cleaned = normalize_text(raw)
    return _VARIANT_SYNONYMS.get(cleaned, cleaned)


def _has_first_edition(*fields: str) -> bool:
    return any(_FIRST_ED_RE.search(field) is not None for field in fields if field)


def _is_reverse_holo(*fields: str) -> bool:
    return any(_REVERSE_HOLO_RE.search(field) is not None for field in fields if field)


def score_candidate(card: CardCatalogRecord, candidate: CardMatchCandidate) -> float:
    """Compute a ``0.0`` – ``100.0`` match confidence score between a catalog card and candidate."""
    # 1. Name score (40 pts)
    card_name = normalize_text(card.name)
    cand_name = normalize_text(candidate.name)
    name_score = (fuzz.token_sort_ratio(card_name, cand_name) / 100.0) * 40.0

    # 2. Local card number score (30 pts)
    card_num = normalize_local_number(card.local_number)
    cand_num = normalize_local_number(candidate.card_number)
    if card_num and cand_num:
        if card_num == cand_num:
            num_score = 30.0
        elif card_num in cand_num or cand_num in card_num:
            num_score = 12.0
        else:
            num_score = 0.0
    else:
        num_score = 10.0  # Missing number from provider is neutral-low

    # 3. Set name score (20 pts)
    source_set = card.canonical_set_name or card.set_name
    card_set = normalize_set_name(source_set)
    cand_set = normalize_set_name(candidate.set_name)
    if card_set == "promo" and "promo" in cand_set:
        set_score = 20.0
    elif card_set and cand_set:
        set_score = (fuzz.token_sort_ratio(card_set, cand_set) / 100.0) * 20.0
    else:
        set_score = 0.0

    # 4. Variant score (5 pts)
    card_var = normalize_variant(card.variant)
    cand_var = normalize_variant(candidate.variant)
    if not cand_var:
        variant_score = 2.5
    elif card_var == cand_var:
        variant_score = 5.0
    else:
        variant_score = (fuzz.ratio(card_var, cand_var) / 100.0) * 5.0

    # 5. Language score (5 pts)
    card_lang = card.language_code.strip().upper()
    cand_lang = candidate.language.strip().upper()
    lang_match = card_lang == cand_lang
    lang_score = 5.0 if lang_match else 0.0

    total = name_score + num_score + set_score + variant_score + lang_score

    # Domain-specific mismatch penalties to prevent costly false positives
    if not lang_match:
        total -= 35.0
    if _has_first_edition(card.name, card.variant) != _has_first_edition(
        candidate.name, candidate.variant
    ):
        total -= 25.0
    if _is_reverse_holo(card.variant, card.name) != _is_reverse_holo(
        candidate.variant, candidate.name
    ):
        total -= 20.0

    return round(max(0.0, min(100.0, total)), 1)


def rank_candidates(
    card: CardCatalogRecord,
    candidates: Sequence[CardMatchCandidate],
) -> list[ScoredCandidate]:
    """Score and sort provider candidates from highest to lowest confidence."""
    scored = [
        ScoredCandidate(candidate=cand, confidence=score_candidate(card, cand))
        for cand in candidates
    ]
    scored.sort(key=lambda item: item.confidence, reverse=True)
    return scored


class CardMatcher:
    """Matches SQLite catalog cards to a pricing provider with TTL caching and lock safety."""

    def __init__(
        self,
        db: Database,
        provider: PriceProvider,
        *,
        auto_match_threshold: float = 80.0,
        price_ttl_hours: float = 24.0,
    ) -> None:
        self.db = db
        self.provider = provider
        self.auto_match_threshold = auto_match_threshold
        self.price_ttl_hours = price_ttl_hours

    async def match_and_price_card(
        self,
        card: CardCatalogRecord,
        *,
        force_refresh: bool = False,
    ) -> MatchResult:
        """Resolve a catalog card's provider match and ensure a fresh price quote in SQLite."""
        same_provider = (
            card.matched_provider == self.provider.code and card.provider_card_id is not None
        )

        # Case 1: Locked manual override or already-matched card for the active provider
        if same_provider and card.provider_card_id is not None:
            status = MatchStatus.LOCKED if card.match_locked else MatchStatus.MATCHED
            confidence = 100.0 if card.match_locked else (card.match_confidence or 100.0)

            if not force_refresh:
                cached = self.db.get_latest_price(
                    card.card_id,
                    provider=self.provider.code,
                    ttl_hours=self.price_ttl_hours,
                )
                if cached is not None:
                    return MatchResult(
                        card_id=card.card_id,
                        status=status,
                        confidence=confidence,
                        quote=cached,
                        used_cache=True,
                    )

            quote = await self.provider.get_prices(
                card.provider_card_id,
                language=card.language_code,
            )
            self.db.increment_api_usage(
                self.provider.code,
                count=self.provider.credits_per_call,
            )
            self.db.save_price_quote(card.card_id, quote)
            return MatchResult(
                card_id=card.card_id,
                status=status,
                confidence=confidence,
                quote=quote,
                used_cache=False,
            )

        # Case 2: Locked to a DIFFERENT provider — never overwrite the manual lock
        if card.match_locked:
            cached = self.db.get_latest_price(card.card_id, ttl_hours=self.price_ttl_hours)
            return MatchResult(
                card_id=card.card_id,
                status=MatchStatus.LOCKED,
                confidence=100.0,
                quote=cached,
                used_cache=cached is not None,
            )

        # Case 3: Unmatched (or switching providers) -> search & score
        raw_candidates = await self.provider.search_card(card)
        self.db.increment_api_usage(
            self.provider.code,
            count=self.provider.credits_per_call,
        )
        ranked = rank_candidates(card, raw_candidates)

        if not ranked:
            return MatchResult(
                card_id=card.card_id,
                status=MatchStatus.UNMATCHED,
                confidence=0.0,
                candidates=[],
                quote=None,
                used_cache=False,
            )

        best = ranked[0]
        if best.confidence < self.auto_match_threshold:
            return MatchResult(
                card_id=card.card_id,
                status=MatchStatus.NEEDS_REVIEW,
                confidence=best.confidence,
                candidates=ranked[:5],
                quote=None,
                used_cache=False,
            )

        self.db.set_card_match(
            card.card_id,
            provider=self.provider.code,
            provider_card_id=best.candidate.provider_card_id,
            confidence=best.confidence,
            locked=False,
        )

        # Reuse embedded price quote from search when available (saves an API call!)
        if best.candidate.embedded_quote is not None:
            quote = best.candidate.embedded_quote
        else:
            quote = await self.provider.get_prices(
                best.candidate.provider_card_id,
                language=card.language_code,
            )
            self.db.increment_api_usage(
                self.provider.code,
                count=self.provider.credits_per_call,
            )

        self.db.save_price_quote(card.card_id, quote)
        return MatchResult(
            card_id=card.card_id,
            status=MatchStatus.MATCHED,
            confidence=best.confidence,
            matched_candidate=best.candidate,
            candidates=ranked[:5],
            quote=quote,
            used_cache=False,
        )

    async def sync_cards(
        self,
        cards: Sequence[CardCatalogRecord],
        *,
        force_refresh: bool = False,
    ) -> list[MatchResult]:
        """Match and refresh prices sequentially (respecting provider rate limits)."""
        results: list[MatchResult] = []
        for card in cards:
            results.append(await self.match_and_price_card(card, force_refresh=force_refresh))
        return results
