"""Amazon Bedrock, Google Cloud and Azure providers; keys from a command; bearer auth."""

import sys

import httpx
import pytest
from test_anthropic_client import Server

from joshu.core import providers as providers_module
from joshu.core.anthropic_client import AnthropicChatClient
from joshu.core.config import get_config_manager
from joshu.core.llm_client import LLMError, OpenAIChatClient, create_chat_client
from joshu.core.providers import ProviderError, configured_provider_names, get_providers

ENV = [
    "AWS_REGION",
    "AWS_BEARER_TOKEN_BEDROCK",
    "ANTHROPIC_GOOGLE_CLOUD_PROJECT",
    "ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID",
    "ANTHROPIC_GOOGLE_CLOUD_ACCESS_TOKEN",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ENV:
        monkeypatch.delenv(var, raising=False)
    providers_module._COMMAND_KEYS.clear()


def configure(**values):
    config = get_config_manager()
    for key, value in values.items():
        assert config.set(key, value), key


def echo(text):
    return f'"{sys.executable}" -c "print({text!r})"'


# ------------------------------------------------------------------ bedrock


def test_bedrock_uses_the_region_and_the_bedrock_key(monkeypatch):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "bedrock-key")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")

    client = create_chat_client(provider="bedrock")

    assert isinstance(client, AnthropicChatClient)
    assert client.endpoint == "https://bedrock-mantle.eu-west-1.api.aws/anthropic/v1/messages"
    assert client.api_key == "bedrock-key" and client.auth == "api_key"
    assert client.model == "anthropic.claude-sonnet-5-5"


def test_bedrock_region_defaults_to_us_east_1(monkeypatch):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "k")

    client = create_chat_client(provider="bedrock")

    assert client.base_url == "https://bedrock-mantle.us-east-1.api.aws/anthropic"


# ------------------------------------------------------------- google cloud


def test_google_cloud_needs_its_project_and_workspace(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_ACCESS_TOKEN", "t")

    with pytest.raises(LLMError, match="ANTHROPIC_GOOGLE_CLOUD_PROJECT"):
        create_chat_client(provider="google-cloud")
    assert "google-cloud" not in configured_provider_names(get_providers())


def test_google_cloud_sends_a_bearer_token(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_PROJECT", "my-proj")
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "wrkspc_1")
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_ACCESS_TOKEN", "ya29.token")

    client = create_chat_client(provider="google-cloud")
    server = Server()
    client._http = httpx.Client(transport=httpx.MockTransport(server))
    client.max_retries = 0
    client.complete([{"role": "user", "content": "hi"}])

    request = server.requests[0]
    assert str(request.url) == (
        "https://claude.googleapis.com/v1/projects/my-proj/locations/global"
        "/workspaces/wrkspc_1/invoke/v1/messages"
    )
    assert request.headers["authorization"] == "Bearer ya29.token"
    assert "x-api-key" not in request.headers


def test_google_cloud_token_comes_from_the_command(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_PROJECT", "p")
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "w")
    configure(providers={"google-cloud": {"api_key_command": echo("from-gcloud")}})

    client = create_chat_client(provider="google-cloud")

    assert client.api_key == "from-gcloud"
    assert client.api_key_provider is not None  # fetched again when it goes stale


# ---------------------------------------------------------------- key command


def test_command_key_is_cached_until_its_ttl(monkeypatch):
    runs = []
    real = providers_module.subprocess.run

    def counting(*args, **kwargs):
        runs.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(providers_module.subprocess, "run", counting)
    command = echo("tok")

    assert providers_module.command_key(command, 3000) == "tok"
    assert providers_module.command_key(command, 3000) == "tok"
    assert len(runs) == 1
    assert providers_module.command_key(command, 0) == "tok"
    assert len(runs) == 2


def test_a_failing_command_gives_no_key():
    command = f'"{sys.executable}" -c "import sys; sys.exit(3)"'

    assert providers_module.command_key(command, 60) is None


def test_custom_provider_with_a_key_command_and_bearer_auth():
    configure(
        provider="gateway",
        model="claude-sonnet-5-5",
        providers={
            "gateway": {
                "base_url": "https://gw.example.com",
                "protocol": "anthropic",
                "api_key_command": echo("gw-token"),
                "auth": "bearer",
            }
        },
    )

    client = create_chat_client()

    assert client.api_key == "gw-token" and client.auth == "bearer"


def test_unknown_auth_is_refused():
    with pytest.raises(ProviderError, match="auth must be"):
        get_providers({"x": {"base_url": "https://x", "auth": "magic"}})


def test_a_missing_key_names_the_command(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_PROJECT", "p")
    monkeypatch.setenv("ANTHROPIC_GOOGLE_CLOUD_WORKSPACE_ID", "w")
    failing = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    configure(providers={"google-cloud": {"api_key_command": failing}})

    with pytest.raises(LLMError, match="ANTHROPIC_GOOGLE_CLOUD_ACCESS_TOKEN or make"):
        create_chat_client(provider="google-cloud")


# ------------------------------------------------------------------- azure


def test_azure_uses_the_v1_endpoint_of_the_resource(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://myres.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")

    client = create_chat_client(provider="azure", model="my-deployment")

    assert isinstance(client, OpenAIChatClient)
    assert client.base_url == "https://myres.openai.azure.com/openai/v1"
    assert client.model == "my-deployment"


def test_azure_without_its_endpoint_is_not_configured(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-key")

    assert "azure" not in configured_provider_names(get_providers())
    with pytest.raises(LLMError, match="AZURE_OPENAI_ENDPOINT"):
        create_chat_client(provider="azure", model="d")
