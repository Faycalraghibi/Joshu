"""
Cost of model requests.

Providers that report cost (OpenRouter returns it in the usage of every
response) are taken at their word. For others, `model_pricing` in config.yaml
gives prices in USD per million tokens, and Claude, OpenAI and Gemini models have
built-in prices (BUILTIN_PRICES):

    model_pricing:
      my-model: {input: 0.40, output: 1.60, cache_read: 0.10}

Tokens read from the prompt cache cost `cache_read` and tokens written to it
`cache_write` (both default to `input`).

A request whose cost can't be determined makes the total unknown rather than
silently counting it as free.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional


def _claude(input_usd: float, output_usd: float, cache_read: float, **extra: Any) -> Dict[str, Any]:
    """A Claude price: 5-minute cache writes cost 1.25x input (the cache Joshu uses)."""
    return {
        "input": input_usd,
        "output": output_usd,
        "cache_read": cache_read,
        "cache_write": input_usd * 1.25,
        **extra,
    }


# USD per million tokens, from https://platform.claude.com/docs/en/about-claude/pricing
# (checked 2026-12-08). Keys are Claude API model ids; dated, Bedrock, Vertex and
# OpenRouter forms of the same ids find them too (see price_for).
_OPUS_4_5 = _claude(5, 25, 0.50)
_SONNET_4 = _claude(3, 15, 0.30)
BUILTIN_PRICES: Dict[str, Dict[str, Any]] = {
    "claude-fable-5-2": _claude(8, 40, 0.20),
    "claude-mythos-5-2": _claude(8, 40, 0.20),
    "claude-fable-5-1": _claude(10, 50, 0.25),
    "claude-mythos-5-1": _claude(10, 50, 0.25),
    "claude-fable-5": _claude(10, 50, 1.0),
    "claude-mythos-5": _claude(10, 50, 1.0),
    "claude-opus-5-5": _claude(4, 20, 0.20),
    "claude-opus-5": _OPUS_4_5,
    "claude-opus-4-8": _OPUS_4_5,
    "claude-opus-4-7": _OPUS_4_5,
    "claude-opus-4-6": _OPUS_4_5,
    "claude-opus-4-5": _OPUS_4_5,
    "claude-opus-4-1": _claude(15, 75, 1.50),
    "claude-opus-4": _claude(15, 75, 1.50),
    "claude-sonnet-5-5": _claude(2, 10, 0.10),
    "claude-sonnet-5": _claude(2, 10, 0.20),
    "claude-sonnet-4-6": _SONNET_4,
    "claude-sonnet-4-5": _SONNET_4,
    "claude-sonnet-4": _SONNET_4,
    # Prompts over 100,000 tokens (cache reads and writes included) cost more
    "claude-haiku-5-5": _claude(
        0.10, 0.50, 0.01, above={"tokens": 100_000, **_claude(0.50, 2.50, 0.05)}
    ),
    "claude-haiku-4-5": _claude(1, 5, 0.10),
}


def _plain(
    input_usd: float, output_usd: float, cache_read: Optional[float] = None, **extra: Any
) -> Dict[str, Any]:
    """A price with free cache writes (OpenAI's and Gemini's implicit caching)."""
    return {
        "input": input_usd,
        "output": output_usd,
        "cache_read": input_usd if cache_read is None else cache_read,
        "cache_write": input_usd,
        **extra,
    }


def _long(threshold: int, short: Dict[str, Any], long: Dict[str, Any]) -> Dict[str, Any]:
    """`short`, and `long` for prompts over `threshold` tokens."""
    return {**short, "above": {"tokens": threshold, **long}}


# Standard tier, text tokens, USD per million, from
# https://developers.openai.com/api/docs/pricing (checked 2026-12-09). Prompts
# over 272K tokens cost more for the models that list a long-context price.
# Keys use the normalized form (gpt-5-4 for gpt-5.4 and openai/gpt-5.4).
_K272 = 272_000
BUILTIN_PRICES.update(
    {
        "gpt-6-2-astra": _long(_K272, _plain(8, 40, 0.40), _plain(16, 60, 0.80)),
        "gpt-6-2-sol": _long(_K272, _plain(2, 10, 0.10), _plain(4, 15, 0.20)),
        "gpt-6-astra": _long(_K272, _plain(10, 50, 1.0), _plain(20, 75, 2.0)),
        "gpt-6-1-sol": _long(_K272, _plain(2, 10, 0.10), _plain(4, 15, 0.20)),
        "gpt-6-1-terra": _long(_K272, _plain(1, 5, 0.05), _plain(2, 7.5, 0.10)),
        "gpt-6-luna": _long(_K272, _plain(0.10, 0.50, 0.01), _plain(0.20, 0.75, 0.02)),
        "gpt-6-sol": _long(_K272, _plain(2, 10, 0.20), _plain(4, 15, 0.40)),
        "gpt-5-6-sol": _long(_K272, _plain(5, 30, 0.50), _plain(10, 45, 1.0)),
        "gpt-5-6-terra": _long(_K272, _plain(2, 12, 0.20), _plain(4, 18, 0.40)),
        "gpt-5-6-luna": _long(_K272, _plain(0.20, 1.20, 0.02), _plain(0.40, 1.80, 0.04)),
        "gpt-5-5": _long(_K272, _plain(5, 30, 0.50), _plain(10, 45, 1.0)),
        "gpt-5-5-pro": _long(_K272, _plain(30, 180), _plain(60, 270)),
        "gpt-5-4": _long(_K272, _plain(2.50, 15, 0.25), _plain(5, 22.5, 0.50)),
        "gpt-5-4-pro": _long(_K272, _plain(30, 180), _plain(60, 270)),
        "gpt-5-4-mini": _plain(0.75, 4.50, 0.075),
        "gpt-5-4-nano": _plain(0.20, 1.25, 0.02),
        "gpt-5-3-codex": _plain(1.75, 14, 0.175),
        "gpt-5-2": _plain(1.75, 14, 0.175),
        "gpt-5-2-pro": _plain(21, 168),
        "gpt-5-1": _plain(1.25, 10, 0.125),
        "gpt-5": _plain(1.25, 10, 0.125),
        "gpt-5-mini": _plain(0.25, 2, 0.025),
        "gpt-5-nano": _plain(0.05, 0.40, 0.005),
        "gpt-5-pro": _plain(15, 120),
        "gpt-4-1": _plain(2, 8, 0.50),
        "gpt-4-1-mini": _plain(0.40, 1.60, 0.10),
        "gpt-4o": _plain(2.50, 10, 1.25),
        "gpt-4o-mini": _plain(0.15, 0.60, 0.075),
        "o3": _plain(2, 8, 0.50),
        "o3-pro": _plain(20, 80),
    }
)

# Paid tier, text tokens, USD per million, from https://aistudio.google.com/docs/pricing
# (checked 2026-12-09). Models whose price changes on 2027-01-01 are left out
# until then: set them in `model_pricing`.
BUILTIN_PRICES.update(
    {
        "gemini-4-carbon": _plain(4, 20, 0.20),
        "gemini-4-neon": _plain(3, 15, 0.15),
        "gemini-4-hydrogen": _plain(1.50, 7.50, 0.075),
        "gemini-3-5-flash-lite": _plain(0.30, 2.50, 0.03),
        "gemini-3-1-flash-lite": _plain(0.25, 1.50, 0.025),
        "gemini-3-1-pro-preview": _long(200_000, _plain(2, 12, 0.20), _plain(4, 18, 0.40)),
    }
)


def _normalize(model: str) -> str:
    """claude-sonnet-4-5 from anthropic/claude-sonnet-4.5, us.anthropic.claude-...,
    claude-...@20250929 or claude-...-20250929."""
    name = model.strip().lower().rsplit("/", 1)[-1]
    name = re.sub(r"^(?:[a-z]+\.)?anthropic\.", "", name)
    name = name.split("@", 1)[0].replace(".", "-")
    name = re.sub(r"-v\d+(?::\d+)?$", "", name)  # Bedrock's -v1:0
    return re.sub(r"-(?:\d{8}|latest)$", "", name)


def price_for(model: str, pricing: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The price of `model`: from `pricing` (config) first, then the built-in table."""
    for table in (pricing or {}, BUILTIN_PRICES):
        price = table.get(model)
        if price is None and model:
            price = table.get(_normalize(model))
        if isinstance(price, dict):
            return price
    return None


@dataclass
class CostTracker:
    """Running cost of a conversation."""

    total_usd: float = 0.0
    unknown_requests: int = 0

    @property
    def known(self) -> bool:
        return self.unknown_requests == 0

    def add(self, cost: Optional[float]) -> None:
        if cost is None:
            self.unknown_requests += 1
        else:
            self.total_usd += cost

    def merge(self, other: "CostTracker") -> None:
        self.total_usd += other.total_usd
        self.unknown_requests += other.unknown_requests

    def as_dict(self) -> Dict[str, Any]:
        return {"total_usd": self.total_usd, "unknown_requests": self.unknown_requests}

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "CostTracker":
        data = data or {}
        return cls(
            total_usd=float(data.get("total_usd", 0.0) or 0.0),
            unknown_requests=int(data.get("unknown_requests", 0) or 0),
        )


def request_cost(
    usage: Dict[str, Any], model: str, pricing: Optional[Dict[str, Any]] = None
) -> Optional[float]:
    """
    Cost in USD of one request, or None when it can't be determined.

    Args:
        usage: Usage from the response; a provider-reported `cost` wins.
            `cached_tokens` and `cache_write_tokens` are parts of `prompt_tokens`
        model: Model id, looked up in `pricing`, then in the built-in table
        pricing: model id -> {"input", "output", "cache_read", "cache_write"}
            in USD per million tokens
    """
    if usage.get("cost") is not None:
        return float(usage["cost"])

    price = price_for(model, pricing)
    if price is None:
        return None
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    above = price.get("above")
    if isinstance(above, dict) and prompt > int(above.get("tokens", 0)):
        price = above
    try:
        input_price = float(price.get("input", 0))
        output_price = float(price.get("output", 0))
        read_price = float(price.get("cache_read", input_price))
        write_price = float(price.get("cache_write", input_price))
    except (TypeError, ValueError):
        return None
    cached = int(usage.get("cached_tokens", 0) or 0)
    written = int(usage.get("cache_write_tokens", 0) or 0)
    plain = max(0, prompt - cached - written)
    return (
        plain * input_price
        + cached * read_price
        + written * write_price
        + int(usage.get("completion_tokens", 0) or 0) * output_price
    ) / 1_000_000


def format_cost(tracker: CostTracker) -> str:
    """'$0.0123', or 'cost unknown' (with a known lower bound if any)."""
    if tracker.known:
        return f"${tracker.total_usd:.4f}"
    if tracker.total_usd:
        return f"at least ${tracker.total_usd:.4f} (some prices unknown)"
    return "cost unknown"
