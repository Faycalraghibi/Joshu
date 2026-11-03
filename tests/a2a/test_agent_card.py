"""Tests for the A2A agent card metadata endpoint."""

import asyncio

from joshu.a2a.server import agent_card
from joshu.core.config import get_config_manager


def test_agent_card_lists_configured_provider_and_model():
    config = get_config_manager()
    config.set("provider", "openrouter")
    config.set("model", "anthropic/claude-sonnet-4")

    card = asyncio.run(agent_card())
    assert card.supported_models == ["openrouter/anthropic/claude-sonnet-4"]
    assert "gemini-2.0-flash-exp" not in card.supported_models
    assert "gpt-4" not in card.supported_models


def test_agent_card_does_not_duplicate_provider_prefix():
    config = get_config_manager()
    config.set("provider", "nvidia")
    config.set("model", "nvidia/nemotron-3.5-lightning-30b-a3b")

    card = asyncio.run(agent_card())
    assert card.supported_models == ["nvidia/nemotron-3.5-lightning-30b-a3b"]
