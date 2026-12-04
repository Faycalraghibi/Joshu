"""Built-in prices for Claude models; cached and cache-written tokens at their own prices."""

import pytest

from joshu.core.anthropic_client import _usage_dict
from joshu.core.costs import BUILTIN_PRICES, price_for, request_cost


def mtok(n):
    return n * 1_000_000


@pytest.mark.parametrize(
    "model, key",
    [
        ("claude-opus-5-5", "claude-opus-5-5"),
        ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
        ("claude-opus-4-20250514", "claude-opus-4"),
        ("claude-opus-4-1-20250805", "claude-opus-4-1"),
        ("anthropic/claude-sonnet-4.6", "claude-sonnet-4-6"),
        ("anthropic.claude-haiku-5-5", "claude-haiku-5-5"),
        ("global.anthropic.claude-fable-5-2", "claude-fable-5-2"),
        ("claude-opus-4-1@20250805", "claude-opus-4-1"),
        ("CLAUDE-SONNET-5", "claude-sonnet-5"),
    ],
)
def test_model_ids_find_their_price(model, key):
    assert price_for(model) == BUILTIN_PRICES[key]


@pytest.mark.parametrize("model", ["gpt-4.1", "claude-opus-9", "claude-sonnet-5-5-turbo", ""])
def test_unknown_models_have_no_price(model):
    assert price_for(model) is None


def test_plain_request():
    usage = {"prompt_tokens": mtok(1), "completion_tokens": mtok(1)}

    assert request_cost(usage, "claude-opus-5-5") == pytest.approx(4 + 20)


def test_cache_reads_and_writes_at_their_prices():
    # 1M prompt: 600k read from the cache, 300k written to it, 100k plain
    usage = {
        "prompt_tokens": mtok(1),
        "cached_tokens": 600_000,
        "cache_write_tokens": 300_000,
        "completion_tokens": 0,
    }

    expected = 0.1 * 4 + 0.6 * 0.20 + 0.3 * 5.0  # Opus 5.5: $4 in, $0.20 hit, $5 5m write
    assert request_cost(usage, "claude-opus-5-5") == pytest.approx(expected)


def test_haiku_5_5_costs_more_past_100k_prompt_tokens():
    small = {"prompt_tokens": 100_000, "completion_tokens": mtok(1)}
    large = {"prompt_tokens": 100_001, "completion_tokens": mtok(1)}

    assert request_cost(small, "claude-haiku-5-5") == pytest.approx(0.1 * 0.10 + 0.50)
    assert request_cost(large, "claude-haiku-5-5") == pytest.approx(100_001 * 0.5 / 1e6 + 2.50)


def test_configured_prices_win_and_can_price_the_cache():
    pricing = {
        "claude-opus-5-5": {"input": 1, "output": 1},
        "my-model": {"input": 2, "output": 8, "cache_read": 0.5},
    }

    assert request_cost(
        {"prompt_tokens": mtok(1), "completion_tokens": 0}, "claude-opus-5-5", pricing
    ) == pytest.approx(1)
    usage = {"prompt_tokens": mtok(1), "cached_tokens": mtok(1), "completion_tokens": 0}
    assert request_cost(usage, "my-model", pricing) == pytest.approx(0.5)


def test_without_a_cache_price_cached_tokens_cost_full_input():
    usage = {"prompt_tokens": mtok(1), "cached_tokens": mtok(1), "completion_tokens": 0}

    assert request_cost(usage, "m", {"m": {"input": 2, "output": 8}}) == pytest.approx(2)


def test_reported_cost_still_wins():
    assert request_cost({"cost": 0.25, "prompt_tokens": mtok(1)}, "claude-opus-5-5") == 0.25


def test_anthropic_usage_reports_cache_writes():
    usage = _usage_dict(
        {
            "input_tokens": 10,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 30,
            "output_tokens": 5,
        }
    )

    assert usage["prompt_tokens"] == 60
    assert usage["cached_tokens"] == 30 and usage["cache_write_tokens"] == 20
