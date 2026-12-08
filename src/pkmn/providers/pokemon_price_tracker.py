"""PokemonPriceTracker API v2 provider (free-tier MVP: 100 credits/day, EN + JP + eBay PSA)."""

import asyncio
import os
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from pkmn.models import CardCatalogRecord, CardMatchCandidate, PriceQuote
from pkmn.providers.base import ProviderAuthError, ProviderError, ProviderRateLimitError

_DEFAULT_BASE_URL = "https://www.pokemonpricetracker.com/api/v2"
_GRADE_KEY_RE = re.compile(r"^(psa|cgc|bgs|sgc|tag)[_\s-]?(\d+(?:[._]\d+)?)$", re.IGNORECASE)


def parse_grade_key(raw_key: str) -> tuple[str, str] | None:
    """Normalize provider grade keys like ``'psa10'``, ``'cgc9_5'``, or ``'bgs95'``.

    Returns ``(GRADER, GRADE_STR)`` (e.g., ``('CGC', '9.5')``) or ``None`` if unrecognized.
    """
    match = _GRADE_KEY_RE.match(raw_key.strip())
    if not match:
        return None
    grader = match.group(1).upper()
    raw_num = match.group(2).replace("_", ".")
    if "." not in raw_num and len(raw_num) == 2 and raw_num != "10" and raw_num.endswith("5"):
        raw_num = f"{raw_num[0]}.{raw_num[1]}"
    try:
        numeric = float(raw_num)
    except ValueError:
        return None
    if not (1.0 <= numeric <= 10.0):
        return None
    grade_str = str(int(numeric)) if numeric.is_integer() else f"{numeric:g}"
    return grader, grade_str


def _extract_ungraded_price(item: dict[str, Any]) -> float | None:
    prices = item.get("prices")
    if not isinstance(prices, dict):
        return None
    for key in ("market", "marketRaw", "mid", "low"):
        val = prices.get(key)
        if isinstance(val, (int, float)) and val > 0:
            return round(float(val), 2)
    return None


def _extract_graded_prices(item: dict[str, Any]) -> dict[str, dict[str, float]]:
    result: dict[str, dict[str, float]] = {}

    # Primary documented v2 shape: item["ebay"]["salesByGrade"]
    ebay = item.get("ebay")
    if isinstance(ebay, dict):
        sales_by_grade = ebay.get("salesByGrade")
        if isinstance(sales_by_grade, dict):
            for raw_key, stats in sales_by_grade.items():
                parsed = parse_grade_key(str(raw_key))
                if parsed is None:
                    continue
                price_val: float | None = None
                if isinstance(stats, dict):
                    for field in ("medianPrice", "averagePrice", "marketPrice", "price"):
                        candidate = stats.get(field)
                        if isinstance(candidate, (int, float)) and candidate > 0:
                            price_val = float(candidate)
                            break
                elif isinstance(stats, (int, float)) and stats > 0:
                    price_val = float(stats)
                if price_val is not None:
                    grader, grade_str = parsed
                    result.setdefault(grader, {})[grade_str] = round(price_val, 2)

    # Secondary/fallback shape: item["ebayGraded"][grader][grade_key]
    ebay_graded = item.get("ebayGraded")
    if isinstance(ebay_graded, dict):
        for raw_grader, grade_map in ebay_graded.items():
            if not isinstance(grade_map, dict):
                continue
            for raw_key, val in grade_map.items():
                if not isinstance(val, (int, float)) or val <= 0:
                    continue
                parsed = parse_grade_key(str(raw_key))
                if parsed is None:
                    parsed = parse_grade_key(f"{raw_grader}{raw_key}")
                if parsed is None:
                    continue
                grader, grade_str = parsed
                result.setdefault(grader, {}).setdefault(grade_str, round(float(val), 2))

    return result


def parse_ppt_card(
    item: dict[str, Any],
    *,
    default_language: str = "EN",
) -> CardMatchCandidate | None:
    """Convert a raw PokemonPriceTracker card JSON object into a ``CardMatchCandidate``."""
    raw_id = item.get("tcgPlayerId") or item.get("tcgplayerId") or item.get("id")
    name = item.get("name")
    if raw_id is None or not name:
        return None

    raw_prices = item.get("prices")
    prices_obj: dict[str, Any] = raw_prices if isinstance(raw_prices, dict) else {}
    variant = (
        str(prices_obj.get("primaryPrinting") or item.get("variant") or item.get("rarity") or "")
        .strip()
    )
    set_name = str(item.get("setName") or item.get("set") or "").strip()
    card_number = str(item.get("cardNumber") or item.get("number") or "").strip()

    raw_lang = str(item.get("language") or default_language).strip().upper()
    language = "JP" if raw_lang in {"JP", "JA", "JAPANESE"} else raw_lang[:2] or default_language

    ungraded = _extract_ungraded_price(item)
    graded = _extract_graded_prices(item)
    embedded_quote = (
        PriceQuote(
            provider="pokemon_price_tracker",
            ungraded_price=ungraded,
            graded_prices=graded,
            fetched_at=datetime.now(UTC),
        )
        if (ungraded is not None or graded)
        else None
    )

    return CardMatchCandidate(
        provider="pokemon_price_tracker",
        provider_card_id=str(raw_id),
        name=str(name).strip(),
        set_name=set_name,
        card_number=card_number,
        variant=variant,
        language=language,
        embedded_quote=embedded_quote,
    )


class PokemonPriceTrackerProvider:
    """Async HTTP client for ``pokemonpricetracker.com`` API v2."""

    code: str = "pokemon_price_tracker"
    display_name: str = "PokemonPriceTracker (Free Tier)"
    credits_per_call: int = 2  # Base lookup (1) + includeEbay=true (1)

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        min_interval_seconds: float = 0.25,
        max_retries: int = 3,
        timeout_seconds: float = 20.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = (api_key or os.getenv("PPT_API_KEY") or "").strip()
        self.base_url = base_url.rstrip("/")
        self.min_interval_seconds = min_interval_seconds
        self.max_retries = max_retries
        self.last_credits_consumed: int = 0
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_seconds,
        )
        self._rate_lock = asyncio.Lock()
        self._last_request_ts = 0.0

    def _require_api_key(self) -> str:
        if not self.api_key:
            raise ProviderAuthError(
                "Missing PPT_API_KEY. Set PPT_API_KEY in your .env file or pass api_key explicitly."
            )
        return self.api_key

    async def _throttle(self) -> None:
        async with self._rate_lock:
            now = time.monotonic()
            wait = self.min_interval_seconds - (now - self._last_request_ts)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_ts = time.monotonic()

    async def _request_cards(self, params: dict[str, str | int]) -> list[dict[str, Any]]:
        api_key = self._require_api_key()
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            await self._throttle()
            try:
                response = await self._client.get(
                    f"{self.base_url}/cards",
                    params=params,
                    headers=headers,
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise ProviderError(f"PokemonPriceTracker request failed: {exc}") from exc

            if response.status_code in (401, 403):
                raise ProviderAuthError(
                    f"PokemonPriceTracker rejected API key (HTTP {response.status_code})."
                )
            if response.status_code == 429:
                if attempt < self.max_retries:
                    retry_after = response.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else (
                        0.5 * (2**attempt)
                    )
                    await asyncio.sleep(delay)
                    continue
                raise ProviderRateLimitError(
                    "PokemonPriceTracker rate limit or daily credit quota exceeded (HTTP 429)."
                )
            if response.status_code >= 500:
                last_error = ProviderError(
                    f"PokemonPriceTracker server error (HTTP {response.status_code})."
                )
                if attempt < self.max_retries:
                    await asyncio.sleep(0.5 * (2**attempt))
                    continue
                raise last_error
            if response.status_code >= 400:
                raise ProviderError(
                    f"PokemonPriceTracker error (HTTP {response.status_code}): {response.text[:200]}"
                )

            payload = response.json()
            metadata = payload.get("metadata") if isinstance(payload, dict) else None
            if isinstance(metadata, dict):
                consumed = metadata.get("apiCallsConsumed")
                if isinstance(consumed, dict):
                    credits = consumed.get("total") or consumed.get("credits")
                    if isinstance(credits, int):
                        self.last_credits_consumed = credits
                        self.credits_per_call = credits

            data = payload.get("data", []) if isinstance(payload, dict) else []
            if isinstance(data, dict):
                return [data]
            return [item for item in data if isinstance(item, dict)]

        raise ProviderError(f"PokemonPriceTracker request failed: {last_error}")

    async def search_card(self, card: CardCatalogRecord) -> list[CardMatchCandidate]:
        query = f"{card.name} {card.local_number}".strip()
        params: dict[str, str | int] = {
            "search": query,
            "includeEbay": "true",
            "limit": 10,
        }
        if card.language_code.upper() == "JP":
            params["language"] = "japanese"

        items = await self._request_cards(params)
        candidates: list[CardMatchCandidate] = []
        for item in items:
            parsed = parse_ppt_card(item, default_language=card.language_code)
            if parsed is not None:
                candidates.append(parsed)
        return candidates

    async def get_prices(
        self,
        provider_card_id: str,
        *,
        language: str = "EN",
    ) -> PriceQuote:
        params: dict[str, str | int] = {
            "tcgPlayerId": provider_card_id,
            "includeEbay": "true",
        }
        if language.upper() == "JP":
            params["language"] = "japanese"

        items = await self._request_cards(params)
        if not items:
            raise ProviderError(
                f"PokemonPriceTracker returned no price data for tcgPlayerId={provider_card_id!r}."
            )

        candidate = parse_ppt_card(items[0], default_language=language)
        if candidate is None or candidate.embedded_quote is None:
            return PriceQuote(
                provider=self.code,
                ungraded_price=None,
                graded_prices={},
                fetched_at=datetime.now(UTC),
            )
        return candidate.embedded_quote

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
