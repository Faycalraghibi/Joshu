"""
Model providers.

Joshu talks to every provider through the OpenAI-compatible chat API, which
nearly all providers (and local servers) expose. A provider is just a base URL,
where to find its API key, and optional headers. Common providers are built in;
any other is added under `providers:` in config.yaml:

    provider: mycloud
    model: some-model-id
    providers:
      mycloud:
        base_url: https://api.mycloud.example/v1
        api_key_env: MYCLOUD_API_KEY

Built-in entries can be overridden the same way (e.g. a different base_url).
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_PROVIDER = "nvidia"


@dataclass(frozen=True)
class Provider:
    """An OpenAI-compatible endpoint."""

    name: str
    base_url: str
    api_key_env: Optional[str] = None  # environment variable holding the key
    api_key: Optional[str] = None  # literal key (prefer api_key_env)
    headers: Dict[str, str] = field(default_factory=dict)
    default_model: Optional[str] = None
    requires_key: bool = True  # local servers don't need one
    description: str = ""
    # Extra fields sent with every request (OpenAI SDK extra_body)
    request_options: Dict[str, Any] = field(default_factory=dict)
    # Model id prefixes ("*" = all) whose requests get prompt-cache breakpoints
    cache_control_models: List[str] = field(default_factory=list)
    # Extra fields that turn a reasoning model's thinking off for one request
    # (the `thinking` setting); empty when the provider has no such switch
    no_thinking_options: Dict[str, Any] = field(default_factory=dict)
    # Extra fields that ask for more reasoning for one request ("think hard",
    # "ultrathink" in the prompt); empty: the request just thinks
    high_effort_options: Dict[str, Any] = field(default_factory=dict)
    # The wire protocol: "openai" (chat completions, the default), "anthropic"
    # (native Messages API), or "openai_responses" (OpenAI Responses API)
    protocol: str = "openai"
    # A command printing the key (a short-lived token): run when no key is
    # set, and again after api_key_ttl seconds
    api_key_command: Optional[str] = None
    api_key_ttl: int = 3000
    # "api_key": the protocol's own header (x-api-key for anthropic);
    # "bearer": Authorization: Bearer <key>
    auth: str = "api_key"

    def resolve_api_key(self) -> Optional[str]:
        """The API key: the config value, the environment, or api_key_command."""
        if self.api_key:
            return self.api_key
        if self.api_key_env and os.getenv(self.api_key_env):
            return os.getenv(self.api_key_env)
        if self.api_key_command:
            return command_key(self.api_key_command, self.api_key_ttl)
        return None

    def has_key_source(self) -> bool:
        """A key is set, or the key command's program exists (without running it)."""
        if self.api_key or (self.api_key_env and os.getenv(self.api_key_env)):
            return True
        if self.api_key_command:
            program = shlex.split(self.api_key_command, posix=os.name != "nt")[:1]
            return bool(program) and shutil.which(program[0].strip('"')) is not None
        return False

    def missing_variables(self) -> List[str]:
        """Environment variables the base URL needs that aren't set."""
        return [
            name
            for name, default in _VARIABLE.findall(self.base_url)
            if not default and not os.getenv(name)
        ]

    def resolved_base_url(self) -> str:
        """The base URL with ${VAR} and ${VAR:-default} filled in from the environment."""

        def value(match: "re.Match[str]") -> str:
            return os.getenv(match.group(1)) or match.group(2)

        url = _VARIABLE.sub(value, self.base_url)
        return re.sub(r"(?<!:)/{2,}", "/", url)

    def is_configured(self) -> bool:
        """True when the provider can be used (has a key or needs none, and its URL variables)."""
        if self.missing_variables():
            return False
        return not self.requires_key or self.has_key_source()


_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_COMMAND_KEYS: Dict[str, Tuple[float, str]] = {}
_COMMAND_LOCK = threading.Lock()
COMMAND_TIMEOUT = 30


def command_key(command: str, ttl: int) -> Optional[str]:
    """The key printed by `command`, reused for `ttl` seconds."""
    with _COMMAND_LOCK:
        cached = _COMMAND_KEYS.get(command)
        if cached is not None and time.monotonic() - cached[0] < ttl:
            return cached[1]
        try:
            result = subprocess.run(
                command, shell=True, capture_output=True, text=True, timeout=COMMAND_TIMEOUT
            )
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(f"api_key_command failed: {e}")
            return None
        key = result.stdout.strip()
        if result.returncode != 0 or not key:
            logger.warning(
                f"api_key_command exited with {result.returncode}: {result.stderr[:200]}"
            )
            return None
        _COMMAND_KEYS[command] = (time.monotonic(), key)
        return key


BUILTIN_PROVIDERS: Dict[str, Provider] = {
    p.name: p
    for p in [
        Provider(
            "openrouter",
            "https://openrouter.ai/api/v1",
            api_key_env="OPENROUTER_API_KEY",
            headers={"X-Title": "Joshu Assistant"},
            request_options={"usage": {"include": True}},  # cost in every response
            cache_control_models=["anthropic/"],  # Anthropic needs explicit breakpoints
            no_thinking_options={"reasoning": {"enabled": False}},
            high_effort_options={"reasoning": {"effort": "high"}},
            default_model="poolside/laguna-s-2.1:free",
            description="Hundreds of models from many vendors behind one key",
        ),
        Provider(
            "openai",
            "https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            description="OpenAI",
        ),
        Provider(
            "openai-responses",
            "https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            description="OpenAI (native Responses API, reasoning summaries)",
            protocol="openai_responses",
        ),
        Provider(
            "anthropic",
            "https://api.anthropic.com",
            api_key_env="ANTHROPIC_API_KEY",
            default_model="claude-sonnet-5-5",
            description="Anthropic Claude (native Messages API, prompt caching)",
            protocol="anthropic",
            cache_control_models=["*"],  # explicit breakpoints on every request
        ),
        Provider(
            "bedrock",
            # Claude in Amazon Bedrock: the Messages API on bedrock-mantle
            "https://bedrock-mantle.${AWS_REGION:-us-east-1}.api.aws/anthropic",
            api_key_env="AWS_BEARER_TOKEN_BEDROCK",
            default_model="anthropic.claude-sonnet-5-5",
            description="Claude in Amazon Bedrock (an Amazon Bedrock API key)",
            protocol="anthropic",
            cache_control_models=["*"],
        ),
        Provider(
            "google-cloud",
            # Claude Models on Google Cloud (Anthropic managed)
            "https://claude.googleapis.com/v1/projects/${ANTHROPIC_GOOGLE_CLOUD_PROJECT}"
            "/locations/global/workspaces/${ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID}/invoke",
            api_key_env="ANTHROPIC_GOOGLE_CLOUD_ACCESS_TOKEN",
            api_key_command="gcloud auth application-default print-access-token",
            auth="bearer",
            default_model="claude-sonnet-5-5",
            description="Claude Models on Google Cloud, Anthropic managed (gcloud credentials)",
            protocol="anthropic",
            cache_control_models=["*"],
        ),
        Provider(
            "azure",
            # Azure OpenAI's v1 API; the model is the deployment name
            "${AZURE_OPENAI_ENDPOINT}/openai/v1",
            api_key_env="AZURE_OPENAI_API_KEY",
            description="Azure OpenAI (model = your deployment name)",
        ),
        Provider(
            "gemini",
            "https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key_env="GEMINI_API_KEY",
            description="Google Gemini (OpenAI compatibility endpoint)",
        ),
        Provider(
            "groq",
            "https://api.groq.com/openai/v1",
            api_key_env="GROQ_API_KEY",
            description="Groq",
        ),
        Provider(
            "mistral",
            "https://api.mistral.ai/v1",
            api_key_env="MISTRAL_API_KEY",
            default_model="mistral-large-latest",
            description="Mistral AI",
        ),
        Provider(
            "deepseek",
            "https://api.deepseek.com/v1",
            api_key_env="DEEPSEEK_API_KEY",
            default_model="deepseek-chat",
            description="DeepSeek platform",
        ),
        Provider("xai", "https://api.x.ai/v1", api_key_env="XAI_API_KEY", description="xAI"),
        Provider(
            "together",
            "https://api.together.xyz/v1",
            api_key_env="TOGETHER_API_KEY",
            description="Together AI",
        ),
        Provider(
            "fireworks",
            "https://api.fireworks.ai/inference/v1",
            api_key_env="FIREWORKS_API_KEY",
            description="Fireworks AI",
        ),
        Provider(
            "cerebras",
            "https://api.cerebras.ai/v1",
            api_key_env="CEREBRAS_API_KEY",
            description="Cerebras",
        ),
        Provider(
            "nvidia",
            "https://integrate.api.nvidia.com/v1",
            api_key_env="NVIDIA_API_KEY",
            default_model="nvidia/nemotron-3.5-lightning-30b-a3b",
            description="NVIDIA-hosted open models (free key from build.nvidia.com)",
            no_thinking_options={"chat_template_kwargs": {"enable_thinking": False}},
        ),
        Provider(
            "ollama",
            "http://localhost:11434/v1",
            requires_key=False,
            description="Local models served by Ollama",
        ),
        Provider(
            "lmstudio",
            "http://localhost:1234/v1",
            requires_key=False,
            description="Local models served by LM Studio",
        ),
        Provider(
            "vllm",
            "http://localhost:8000/v1",
            requires_key=False,
            description="vLLM OpenAI-compatible server",
            no_thinking_options={"chat_template_kwargs": {"enable_thinking": False}},
        ),
    ]
}

_PROVIDER_FIELDS = {
    "base_url",
    "api_key_env",
    "api_key",
    "headers",
    "default_model",
    "requires_key",
    "description",
    "request_options",
    "cache_control_models",
    "no_thinking_options",
    "high_effort_options",
    "protocol",
    "api_key_command",
    "api_key_ttl",
    "auth",
}
_PROTOCOLS = {"openai", "anthropic", "openai_responses"}


class ProviderError(ValueError):
    """Invalid or unknown provider configuration."""


def get_providers(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Provider]:
    """
    Built-in providers merged with entries from config.

    Args:
        overrides: The `providers:` config mapping (name -> fields). Fields of a
            built-in provider are overridden; new names define custom providers,
            which need at least `base_url`.

    Raises:
        ProviderError: for malformed entries.
    """
    providers = dict(BUILTIN_PROVIDERS)
    for name, fields in (overrides or {}).items():
        if not isinstance(fields, dict):
            raise ProviderError(f"Provider '{name}' must be a mapping of settings")
        unknown = set(fields) - _PROVIDER_FIELDS
        if unknown:
            raise ProviderError(
                f"Provider '{name}' has unknown settings: {', '.join(sorted(unknown))}"
            )

        if fields.get("auth", "api_key") not in ("api_key", "bearer"):
            raise ProviderError(f"Provider '{name}': auth must be api_key or bearer")
        if fields.get("protocol", "openai") not in _PROTOCOLS:
            raise ProviderError(
                f"Provider '{name}' has an unknown protocol '{fields['protocol']}' "
                f"(use {' or '.join(sorted(_PROTOCOLS))})"
            )

        if name in providers:
            providers[name] = replace(providers[name], **fields)
            continue

        if not fields.get("base_url"):
            raise ProviderError(f"Custom provider '{name}' needs a base_url")
        settings = dict(fields)
        # A custom provider without any key setting is assumed to be local
        settings.setdefault(
            "requires_key",
            bool(
                settings.get("api_key_env")
                or settings.get("api_key")
                or settings.get("api_key_command")
            ),
        )
        providers[name] = Provider(name=name, **settings)
    return providers


def configured_provider_names(providers: Dict[str, Provider]) -> List[str]:
    """Names of providers that have the key they need (local ones always count)."""
    return [name for name, p in providers.items() if p.is_configured()]
