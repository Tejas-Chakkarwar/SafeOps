"""The rate card: a versioned measurement instrument, never part of a run record (decision 0030
§2-§4 and its amendment §2; decision 0031 §21).

Prices live in the JSON artifacts under `rate_cards/`, never in this code. Each row is one
edition of one (provider, model, pricing scope, cache TTL), effective from its `effective_date`
(a UTC date taken from the provider's dated notice, never from `retrieved_at`) until the next
edition of the same key. A record is valued, canonically, under the edition effective at its
`started_at` (0030 amendment §2), so a later price change never rewrites an earlier run's cost.

Rates are parsed as exact decimals from strings. Binary floats never carry money.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit

RATE_CARD_DIR = Path(__file__).resolve().with_name("rate_cards")
FORMAT_VERSION = 1

# What SafeOps' production requests are billed as (models/request.py, decision 0027): the
# first-party Claude API, standard (not batch) streamed Messages, no `inference_geo` (global
# routing, the default), no `speed` (standard speed). One scope for the whole project (0030 §3).
SAFEOPS_PRICING_SCOPE = "claude-api/standard-messages/global-inference/standard-speed"

TOKENS_PER_UNIT = {"per_million_tokens": 1_000_000}
RATE_FIELDS = ("uncached_input_rate", "cache_write_rate", "cache_read_rate", "output_rate")
_TEXT_FIELDS = (
    "rate_card_id",
    "provider",
    "model",
    "platform",
    "pricing_tier",
    "pricing_scope",
    "effective_date_evidence",
    "currency",
    "unit",
    "cache_ttl",
)
_URL_FIELDS = ("retrieved_from", "effective_date_source")
_FIELDS = frozenset({*_TEXT_FIELDS, *_URL_FIELDS, *RATE_FIELDS, "effective_date", "retrieved_at"})


class RateCardError(ValueError):
    """The rate card is malformed, or no edition applies: never a guessed price."""


@dataclass(frozen=True)
class RateRow:
    rate_card_id: str
    provider: str
    model: str
    platform: str
    pricing_tier: str
    pricing_scope: str
    effective_date: date
    effective_date_source: str
    effective_date_evidence: str
    retrieved_at: datetime
    retrieved_from: str
    currency: str
    unit: str
    cache_ttl: str
    uncached_input_rate: Decimal
    cache_write_rate: Decimal
    cache_read_rate: Decimal
    output_rate: Decimal

    def per_token(self, field: str) -> Decimal:
        """One of RATE_FIELDS, in currency per token: exact."""
        return getattr(self, field) / TOKENS_PER_UNIT[self.unit]

    def identity(self) -> dict:
        """The instrument identity every dollar figure carries (0030 §4)."""
        return {
            "rate_card_id": self.rate_card_id,
            "effective_date": self.effective_date.isoformat(),
            "retrieved_at": self.retrieved_at.isoformat().replace("+00:00", "Z"),
            "retrieved_from": self.retrieved_from,
            "pricing_scope": self.pricing_scope,
            "provider": self.provider,
            "model": self.model,
            "cache_ttl": self.cache_ttl,
            "currency": self.currency,
        }


def _rate(value: object, where: str) -> Decimal:
    if not isinstance(value, str):
        raise RateCardError(f"{where} must be a decimal string, not {value!r}")
    try:
        rate = Decimal(value)
    except InvalidOperation:
        raise RateCardError(f"{where} is not a decimal: {value!r}") from None
    if not rate.is_finite() or rate < 0:
        raise RateCardError(f"{where} must be a finite non-negative decimal: {value!r}")
    return rate


def _url(value: object, where: str) -> str:
    parts = urlsplit(value) if isinstance(value, str) else None
    if parts is None or parts.scheme != "https" or not parts.netloc:
        raise RateCardError(f"{where} must be an https URL: {value!r}")
    if parts.query or parts.fragment:
        raise RateCardError(f"{where} must be a clean URL (no query or fragment): {value!r}")
    return value


def parse_row(raw: object, where: str) -> RateRow:
    if not isinstance(raw, dict) or set(raw) != _FIELDS:
        raise RateCardError(f"{where}: fields must be exactly {sorted(_FIELDS)}")
    for key in _TEXT_FIELDS:
        if not isinstance(raw[key], str) or not raw[key]:
            raise RateCardError(f"{where}: {key} must be a non-empty string")
    if raw["unit"] not in TOKENS_PER_UNIT:
        raise RateCardError(f"{where}: unknown unit {raw['unit']!r}")
    try:
        effective = date.fromisoformat(raw["effective_date"])
        retrieved = datetime.fromisoformat(raw["retrieved_at"].replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError) as exc:
        raise RateCardError(f"{where}: bad date: {exc}") from None
    if retrieved.tzinfo is None:
        raise RateCardError(f"{where}: retrieved_at must be timezone-aware")
    if effective > retrieved.astimezone(UTC).date():
        raise RateCardError(f"{where}: effective_date is after retrieved_at")
    return RateRow(
        **{k: raw[k] for k in _TEXT_FIELDS},
        **{k: _url(raw[k], f"{where}: {k}") for k in _URL_FIELDS},
        **{k: _rate(raw[k], f"{where}: {k}") for k in RATE_FIELDS},
        effective_date=effective,
        retrieved_at=retrieved.astimezone(UTC),
    )


def parse_rate_card(data: object, where: str = "rate card") -> tuple[RateRow, ...]:
    if not isinstance(data, dict) or set(data) != {"format_version", "note", "rates"}:
        raise RateCardError(f"{where}: keys must be format_version, note, rates")
    if data["format_version"] != FORMAT_VERSION or isinstance(data["format_version"], bool):
        raise RateCardError(f"{where}: format_version must be {FORMAT_VERSION}")
    if not isinstance(data["rates"], list) or not data["rates"]:
        raise RateCardError(f"{where}: rates must be a non-empty list")
    return tuple(parse_row(r, f"{where}: rates[{i}]") for i, r in enumerate(data["rates"]))


def _key(row: RateRow) -> tuple:
    return (row.provider, row.model, row.pricing_scope, row.cache_ttl)


def check_rows(rows: tuple[RateRow, ...]) -> tuple[RateRow, ...]:
    ids = [r.rate_card_id for r in rows]
    if len(ids) != len(set(ids)):
        raise RateCardError("rate_card_id values must be unique")
    editions = [(*_key(r), r.effective_date) for r in rows]
    if len(editions) != len(set(editions)):
        raise RateCardError("two rows share provider, model, scope, TTL and effective_date")
    return rows


def load_rate_cards(directory: Path = RATE_CARD_DIR) -> tuple[RateRow, ...]:
    rows: list[RateRow] = []
    for path in sorted(Path(directory).glob("*.json")):
        rows.extend(parse_rate_card(json.loads(path.read_text()), path.name))
    if not rows:
        raise RateCardError(f"no rate card in {directory}")
    return check_rows(tuple(rows))


def select_rate(
    rows: tuple[RateRow, ...],
    *,
    provider: str | None,
    model: str | None,
    cache_ttl: str,
    started_at: datetime,
    pricing_scope: str = SAFEOPS_PRICING_SCOPE,
) -> RateRow:
    """The edition effective at `started_at` (its UTC date) for exactly this key. Raises when
    nothing matches or the run predates every edition: never the latest card by default."""
    if started_at.tzinfo is None:
        raise RateCardError("started_at must be timezone-aware")
    day = started_at.astimezone(UTC).date()
    key = (provider, model, pricing_scope, cache_ttl)
    matching = [r for r in rows if _key(r) == key]
    if not matching:
        raise RateCardError(f"no rate card for provider/model/scope/TTL {key}")
    applicable = [r for r in matching if r.effective_date <= day]
    if not applicable:
        first = min(r.effective_date for r in matching)
        raise RateCardError(f"no rate for {key} on {day}: the first edition is {first}")
    return max(applicable, key=lambda r: r.effective_date)
